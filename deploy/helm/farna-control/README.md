# Farna Control Helm Chart

Vendor-neutral Helm chart for the Farna Control stack. Deploys backend API, SAQ workers, frontend SPA, and Redis. Postgres is external/optional.

## Prerequisites

- Kubernetes 1.25+
- Helm 3.10+
- A Postgres 16 database (external or embedded)
- Redis 7+ (external or embedded)

## Quick Start

```bash
# Add the chart (the operator provisions the admin role; the chart creates the app and system roles)
helm install farna-control ./deploy/helm/farna-control \
  --set postgres.host=your-rds-host \
  --set postgres.password=your-password \
  --set postgres.username=farna_control_app \
  --set postgres.adminUsername=modulo \
  --set backend.env.SECRET_KEY=$(openssl rand -hex 32) \
  --set backend.env.FERNET_KEY=$(openssl rand -hex 32) \
  --set backend.admin.users="admin@example.com:your-strong-password" \
  --set backend.env.SAQ_AUTH_USERNAME=admin \
  --set backend.env.SAQ_AUTH_PASSWORD=$(openssl rand -hex 16)
```

The first admin is required and comes from a Secret (see [First Admin](#first-admin)). A strong plaintext password is bcrypt-hashed at seed time; a `$2b$` bcrypt hash is also accepted. Do **not** use `openssl passwd -6` (an sha512-crypt hash the seeder does not understand).

## First Run: Configure an Execution Engine

A fresh install has no execution engine configured. The local runtime provider is
always registered, but it requires an MXC host executor that the container images
do not ship, so it cannot dispatch inside this chart. Until an engine is
configured, a profile-less pipeline resolves the default E2B route and run
creation returns 409 with an actionable refusal naming the missing configuration.
No runner profile is seeded for an unregistered provider. A Docker profile left
behind after `FARNA_CONTROL_DOCKER_HOST` is later removed can still read
`available` while a cached health-probe row is healthy — Docker profile
availability derives from the cached probe rows, not the current
`engine_configured` flag — so use the status strip's Docker-specific
`engine_configured` value as the authoritative signal for such a row.

Choose one engine and apply it with `helm upgrade`. Each workload reads its own
env map, so set the variables under `backend.env`, `saqRunner.env` and
`saqSystem.env`.

### Kubernetes runtime provider (recommended on Kubernetes)

```yaml
serviceAccount:
  automountServiceAccountToken: true
backend:
  env:
    FARNA_CONTROL_KUBERNETES_ENABLED: "1"
    FARNA_CONTROL_KUBERNETES_NAMESPACE: "farna-control"
saqRunner:
  env:
    FARNA_CONTROL_KUBERNETES_ENABLED: "1"
    FARNA_CONTROL_KUBERNETES_NAMESPACE: "farna-control"
saqSystem:
  env:
    FARNA_CONTROL_KUBERNETES_ENABLED: "1"
    FARNA_CONTROL_KUBERNETES_NAMESPACE: "farna-control"
```

`FARNA_CONTROL_KUBERNETES_NAMESPACE` defaults to the backend's built-in
workspace namespace; set it to the namespace the release and the
Role/RoleBinding live in. The chart's namespace helper uses `namespace.name`
when set in values, otherwise the Helm release namespace (`.Release.Namespace`,
which is `default` unless you pass `-n` or `--create-namespace` with a name;
`values.eks.example.yaml` sets `namespace.name: farna-control`). Workspace pods
are created there, and the Role grants access only in that namespace.

Grant the ServiceAccount the namespaced Role and RoleBinding from the
[Kubernetes guide](https://farna.dev/control/docs/kubernetes) (pods, pods/exec,
pods/log — never a ClusterRole). After the rollout the boot seed creates the
**Kubernetes Runner** environment profile (`provider_type: kubernetes`, pinned
to the first-party runner image). Bind that profile to a pipeline (the pipeline
editor's Environment profile select, or
`PATCH /api/v1/pipelines/{pipeline_id}` with `{"environment_profile_id": "<profile id>"}`),
then trigger the run.

### Bundled Runner (Docker)

Point the installation at a Docker engine and set the endpoint on all three
workloads (`FARNA_CONTROL_DOCKER_HOST`). A non-loopback remote endpoint requires
TLS (`DOCKER_TLS_VERIFY` / `DOCKER_CERT_PATH` + the client certs mounted in the
pods); see `docs/security/bundled-runner-operator-guide.md` in the Farna Control
repository.

```yaml
backend:
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
saqRunner:
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
saqSystem:
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
```

After the rollout the boot seed creates the **Bundled Runner (Docker)** profile
once the configured endpoint passes the TLS gate. Bind it to a pipeline, then
trigger the run.

For a remote TLS endpoint, create an operator-managed Secret containing `ca.pem`,
`cert.pem` and `key.pem`, then enable the chart mount. The chart does not generate
or store certificate material:

```yaml
docker:
  tls:
    enabled: true
    existingSecret: farna-control-docker-client
```

The chart mounts that Secret read-only at `/etc/docker/certs` into `backend`,
`saq-runner` and `saq-system`, and sets `DOCKER_TLS_VERIFY=1` and
`DOCKER_CERT_PATH=/etc/docker/certs` in all three workloads. The default is
`docker.tls.enabled: false`. The live kind rehearsal exercises this path in TLS mode
(`--mode tls`) against a TLS-only Docker engine on port 2376 with a real proof
CA, server certificate and client certificate: all three workloads receive the
chart Secret mount and TLS environment, a verified TLS client reaches
`/version` (HTTP 200), and clients without the client certificate, without the
proof CA, or using cleartext HTTP are rejected; see [Runner replica
rehearsal](#runner-replica-rehearsal-kind).

#### Running multiple `saq-runner` replicas

`saqRunner.replicaCount` stays **1** by default because the chart ships no
Docker engine and many installs do not configure one. Set it explicitly to `2`
(or more) only when the whole deployment shares one reachable Docker endpoint:

```yaml
saqRunner:
  replicaCount: 2
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
    FARNA_CONTROL_RUNNER_MACHINE_ID: my-farna-control-deployment
backend:
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
    FARNA_CONTROL_RUNNER_MACHINE_ID: my-farna-control-deployment
saqSystem:
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://your-docker-engine:2376
    FARNA_CONTROL_RUNNER_MACHINE_ID: my-farna-control-deployment
```

Requirements and tradeoffs:

- All three Docker-touching workloads of ONE release (`backend`, `saqRunner`,
  `saqSystem`) must point at the **same** Docker engine. A single release never
  splits its runner replicas across engines: the deployment's capacity and
  orphan sweep are scoped to that one endpoint. To reach a distinct Docker
  engine, install an additional runner-only release (`saqRunnerOnly: true`, see
  below) that shares the primary release's Postgres, Redis and `runs` queue.
- A non-local TCP endpoint requires TLS (`DOCKER_TLS_VERIFY=1` and
  `DOCKER_CERT_PATH` plus the client certificates mounted into the pods). The
  filtered `docker-socket-proxy` topology in `deploy/compose/runner.yml` is the
  private-bridge model, and the kind rehearsal runs two runner pods behind a
  filtered `docker-socket-proxy` endpoint configured with the
  compose allowlist (containers, exec, images, ping/version/info) plus
  `EVENTS=1` for the rehearsal's container-create observer, with no other widening.
  The raw engine listens only on a Unix socket shared with that proxy.
  Alternatively the TLS mode of the same proof uses chart `docker.tls` with a
  mutually-authenticated TLS-only engine on port 2376 and no cleartext or
  insecure-endpoint escape hatch.
  `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT=1`
  exists only for a trusted test bridge and must not be used on an exposed
  endpoint.
- Set the same `FARNA_CONTROL_RUNNER_MACHINE_ID` on all three workloads. The
  chart does not derive one: without it each pod falls back to its hostname, so
  the `saq-system` orphan sweep would only see its own machine id rather than
  every runner pod's workspaces.
- The orphan reconciler is log-only by default. Set
  `RUNNER_RECONCILER_DESTROY_ENABLED=true` on the `saq-system` env map (the
  proof enables it on all three workloads) when the deployment should destroy
  abandoned workspaces carrying its machine id. The sweep is scoped by
  `FARNA_CONTROL_RUNNER_MACHINE_ID`, so a workspace labelled with another
  deployment's machine id is not listed or destroyed.
- To force the two runner pods onto distinct nodes, set the chart's
  `saqRunner.affinity` pod anti-affinity on `kubernetes.io/hostname` (the proof
  uses a required anti-affinity rule and records each pod's actual `nodeName`).
- The engine must already have the dedicated workspace bridge (the chart does
  not create Docker networks). With the default Bundled Runner profile create
  that default bridge on the engine, or set the environment profile's
  `config_json.workspace_network` to the bridge you created. Workspace containers
  attach only to that bridge, never to the engine's default network.
- Every runner replica is an independent consumer of the single `runs` Redis
  queue. SAQ's atomic dequeue and the run claim are at-most-once, and the
  per-organisation `sandbox_concurrency_limit` caps concurrent dispatches across
  all replicas. Raising the replica count adds run capacity, not a higher cap.

The runner-replica harness `scripts/helm-runner-replicas-test.sh` exercises two
runner pods in kind; see [Runner replica rehearsal](#runner-replica-rehearsal-kind)
— deferred topology design evidence (PKG-10), not a Beta or v1 supported topology.

##### Distinct Docker engines with a runner-only release

`saqRunnerOnly: true` (default `false`) renders only the `saq-runner`
Deployment plus the ServiceAccount, Secret and ConfigMap it consumes, and the
runner-scoped PodDisruptionBudget when `pdb.enabled=true` and
`saqRunner.replicaCount>=2`: no backend, frontend, `saq-system`, migration Job,
Service, Namespace, quota, LimitRange, workspace NetworkPolicy, PDB for other
workloads, snapshot PVC or evidence-signing Secret. Use it for an additional
runner deployment that shares the primary release's external Postgres and Redis
(`redis.embedded` must be `false`; the chart fails at render otherwise) while
pointing `saqRunner.env` at its own Docker endpoint:

```yaml
# second release, installed in its own namespace alongside the primary release
saqRunnerOnly: true
saqRunner:
  replicaCount: 1
  env:
    FARNA_CONTROL_DOCKER_HOST: tcp://docker-socket-proxy:2375
    FARNA_CONTROL_RUNNER_MACHINE_ID: my-farna-control-deployment
postgres:
  host: postgres.farna-control.svc.cluster.local
redis:
  host: redis.farna-control.svc.cluster.local
backend:
  env:
    SECRET_KEY: same-as-primary
    FERNET_KEY: same-as-primary
```

The supported `tcp://docker-socket-proxy:2375` name is exempt from the remote
TLS requirement only as that exact host and port, so each release can live in
its own namespace with its own `docker-socket-proxy` Service resolving to its
own engine while keeping one endpoint per release. Set the same
`FARNA_CONTROL_RUNNER_MACHINE_ID` and the same Postgres/Redis values as the
primary release. Keep one `saq-system` (the primary release): all system crons
are fleet-wide deduplicated on the shared queue and the orphan reconciler is
scoped to the endpoint configured on its own deployment. A second engine
therefore needs its own reconciler if its orphans are to be reclaimed. Two
runner pods in two releases, each on its own node and its own Docker engine,
sharing one runs queue, are exercised by the distinct-engine mode of the
runner-replica harness below (design evidence only).

A runner-only release renders a Secret with only the keys its `saq-runner`
Deployment references (`SECRET_KEY`, `FERNET_KEY`, `DATABASE_URL`,
`FARNA_CONTROL_SYSTEM_DATABASE_URL`, `REDIS_URL`); it omits `DATABASE_ADMIN_URL`,
`SAQ_AUTH_USERNAME`, `SAQ_AUTH_PASSWORD`, `REDIS_PASSWORD` and
`FARNA_CONTROL_USERS`. It also renders no workspace NetworkPolicy, so
`workspaceNetworkPolicy.enabled: true` with `saqRunnerOnly: true` fails at
render.

### E2B

Set `FARNA_CONTROL_E2B_API_KEY` under `backend.env`, `saqRunner.env` and
`saqSystem.env` and restart. E2B then registers as the default route, so a
profile-less pipeline can create a run immediately, and you can also create an
`e2b` environment profile to bind explicitly.

## Configuration

### External Postgres (Default)

The chart does NOT deploy Postgres by default. Farna Control requires **two distinct Postgres roles**:

| Role | Purpose | Used by |
|------|---------|---------|
| `farna_control_app` | Restricted runtime role — DML only, no superuser, no BYPASSRLS | `DATABASE_URL` (backend, SAQ workers) |
| `modulo` | Admin/superuser role — migrations, role bootstrap, DDL, pre-upgrade snapshot | `DATABASE_ADMIN_URL` (entrypoint and migration Job) |

The `farna_control_app` role is **created automatically** by `bootstrap_role` on startup — the operator must provision the admin role (`postgres.adminUsername`) as a **PostgreSQL superuser** (not merely CREATEROLE + CREATEDB: `bootstrap_role` creates BYPASSRLS roles such as `farna_control_migrate` and `farna_control_system`, and migrations transfer table ownership to `farna_control_migrate`, both of which require superuser). A third role, `farna_control_system` (LOGIN, BYPASSRLS — see `postgres.systemUsername`), is created by the same bootstrap with the shared password; the chart wires it into `FARNA_CONTROL_SYSTEM_DATABASE_URL`, without which the `dispatcher_reconcile` system cron refuses to run and backend readiness becomes 503 after the post-start warm-up grace.

Set these values:

```yaml
postgres:
  host: your-rds-host.amazonaws.com
  port: 5432
  database: modulo
  username: farna_control_app       # Restricted runtime role (DATABASE_URL)
  adminUsername: modulo      # Admin/superuser role (DATABASE_ADMIN_URL)
  existingSecret: modulo-secrets  # Secret with "password" key
```

Or set `postgres.password` directly (rendered into a Secret). The password is shared between both roles unless your setup requires separate credentials.

### External Redis (Default)

```yaml
redis:
  embedded: false  # Use external Redis
  host: your-redis-host.cache.amazonaws.com
  port: 6379
  db: 0
  existingSecret: modulo-secrets  # Secret with "password" key
```

### Embedded Redis (Development)

Embedded Redis requires authentication. Set either `redis.password` or
`redis.existingSecret`; the chart fails at render time when neither is set.
The password is kept in the Kubernetes Secret and passed to Redis through
`REDIS_PASSWORD`, so it is not rendered into the Deployment command. The
same credential is embedded in `REDIS_URL`, and the probes authenticate with
that environment variable.

```yaml
redis:
  embedded: true
  password: replace-with-a-development-password
  # Or use a pre-created Secret containing a `password` key:
  # existingSecret: modulo-secrets
```

`redis.embedded` is the only switch that controls the embedded Redis Deployment.
(`postgres.enabled`, `redis.enabled` and the former `redisChart.enabled` were
dead config and have been removed. Postgres is always external.)

<a id="required-values"></a>

### Required Values

This section is the canonical reference for the chart's mandatory values; other
files point here instead of restating the failure modes.

The chart **fails at `helm install`** if these values are not supplied (Helm's `required` function enforces this):

| Value | Purpose | Format |
|---|---|---|
| `backend.env.SECRET_KEY` | JWT signing key — all API tokens are signed with this | Any string >= 32 bytes. Generate with: `openssl rand -base64 32` |
| `backend.env.FERNET_KEY` | Connector credential encryption — stored secrets are encrypted at rest with this | URL-safe base64 Fernet key, >= 32 bytes. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `backend.env.SAQ_AUTH_USERNAME` / `SAQ_AUTH_PASSWORD` | SAQ system worker web-UI auth. **The saq-system worker fail-closes without them** — it crash-loops, `dispatcher_reconcile` never runs, and backend `/healthz/ready` becomes 503 after the post-start warm-up grace (the backend pod can become Ready only during that grace). | **Non-empty strings.** Generate with: `openssl rand -hex 16`. The fail-closed check (`saq_worker._assert_system_auth_configured`) is truthiness-only, so an **empty string is rejected too** and crash-loops saq-system at boot. |
| `backend.admin.existingSecret` (preferred) or `backend.admin.users` | First admin credential (`FARNA_CONTROL_USERS`). The chart fails at render if both are empty. Kubernetes is the automated path: the credential comes from your Secret, and browser first-run setup is closed (`FARNA_CONTROL_FIRST_RUN_SETUP=false`). | `existingSecret`: name of a Secret holding `FARNA_CONTROL_USERS`. `users`: `email:password` (strong plaintext, bcrypt-hashed at seed) or `email:$2b$12$hash`. See [First Admin](#first-admin). |

The two keys in the first two rows are validated at runtime by Pydantic (`_MIN_KEY_LEN = 32` in `settings.py`); the SAQ auth pair is enforced by the worker's fail-closed boot check, not Pydantic. In a full release the chart renders all of them into the Kubernetes Secret and all workloads (`backend`, `saq-runner`, `saq-system`) consume them from there. A runner-only release renders only the keys its `saq-runner` Deployment references and omits the SAQ auth pair and the first-admin key.

**Optional but recommended:**

| Value | Purpose |
|---|---|
| `backend.env.FARNA_CONTROL_LICENSE_KEY` / `FARNA_CONTROL_LICENSE_PUBLIC_KEY` | Team license and the public key that verifies it; set both (both are in the license email). The chart also passes them to `saq-runner` and `saq-system`. |

**Set every environment variable through `backend.env` using the canonical `FARNA_CONTROL_*` name.** That is the only spelling settings reads: no pre-rebrand alias is part of the settings contract, and a bare field-name variable such as `USERS` or `DB` is not read at all. The first admin is the one exception: set it through `backend.admin` (a Secret), **not** `backend.env.FARNA_CONTROL_USERS` — the chart fails at render if the plain env form is used (FAR-3082). The system database URL is set as `backend.env.FARNA_CONTROL_SYSTEM_DATABASE_URL`, which is the only key the chart's helper consults when `postgres.host` is unset.

<a id="first-admin"></a>

### First Admin

Kubernetes is the enterprise automated path, so the first admin comes from the
customer's secret manager — never a browser setup screen and never a plaintext
value in the pod spec. The chart seeds `FARNA_CONTROL_USERS` and sets
`FARNA_CONTROL_FIRST_RUN_SETUP=false` so the browser setup screen is closed.

Set exactly one of the two forms. **`existingSecret` is preferred:**

```yaml
backend:
  admin:
    # A Secret you already manage (External Secrets, Vault, SOPS, sealed-secrets).
    existingSecret: farna-control-admin
    existingSecretKey: FARNA_CONTROL_USERS   # default; the key holding the list
```

The Secret's value is the `FARNA_CONTROL_USERS` list, e.g.
`admin@example.com:your-strong-password` (commas separate multiple entries). The
chart references it with a `secretKeyRef` and never renders the value.

For a quick start only, `backend.admin.users` renders the same value into the
chart's own Secret (never the ConfigMap):

```yaml
backend:
  admin:
    users: "admin@example.com:your-strong-password"
```

If both `backend.admin.existingSecret` and `backend.admin.users` are empty, the
chart **fails at render** with a message naming both.

**Password format.** A strong plaintext password is bcrypt-hashed at seed time; a
`$2b$` bcrypt hash is also accepted. Do **not** use `openssl passwd -6` — it emits
an sha512-crypt hash the seeder does not understand.

**First-login roles (FAR-348).** The first seeded account is the organisation
`admin` **and** `is_system_admin`, whatever its email. There is no "email must be
exactly admin" requirement. The first login already carries the system-admin
claim. Until FAR-3094 lands, a token refresh drops that claim; a full sign-out and
sign-in restores it.

### Secrets Management

No literal secrets live in `values.yaml`. Use one of:

1. **existingSecret** (recommended for the admin and production credentials) — reference a pre-created Kubernetes Secret. Use `backend.admin.existingSecret` for the first admin; the same pattern covers Postgres/Redis.
2. **Inline values** — set `postgres.password`, `backend.env.SECRET_KEY`, `backend.env.FERNET_KEY` or `backend.admin.users` directly (rendered into a Secret)

### Evidence signing key (FAR-3133)

The backend signs one run's offline-verifiable evidence pack with an Ed25519 key.
That key is an **identity**: a pack signed before an upgrade must keep verifying
after it, so the chart never regenerates an existing key.

The key is delivered as a **Kubernetes Secret** mounted **read-only** at
`/var/lib/farna/evidence/evidence-signing-key.pem` in every backend pod (Secret
key `evidence-signing-key.pem`). A Secret is readable through the API server, so
a `maxSurge 1` rollout can schedule two backend pods across two nodes off one identity.
The chart previously used a ReadWriteOnce PVC; a RWO claim cannot be mounted by a
surge pod on another node, so that rollout deadlocked.

**How the key is produced (default: `mint: true`, no `existingSecret`):**

- A fresh `helm install` mints an Ed25519 private key with Helm's
  `genPrivateKey "ed25519"` (a generic `randAlphaNum` string is not a usable
  Ed25519 key - the offline verifier needs the matching public key).
- `helm upgrade` reads the live Secret with `lookup` and reuses its data
  **verbatim**, so the key does not change on an upgrade or a rollback.
- The Secret carries `helm.sh/resource-policy: keep`, so `helm uninstall` does not
  delete it and a later re-install reuses it through `lookup`.
- **The failure mode is safe:** if the Secret is missing on an upgrade (a
  connected `helm upgrade` sees the cluster, so an absent Secret means it was
  deleted), the render **fails** rather than minting a replacement. A new key
  would invalidate every evidence pack signed under the lost one.

**Operator-supplied key (`existingSecret`).** Set
`evidenceSigningKey.existingSecret` (and `existingSecretKey` if the key inside it
is not named `evidence-signing-key.pem`). When it is set the chart generates
nothing and mounts your Secret. This is the **supported GitOps path**: a
`helm template` render cannot see the cluster, so it cannot safely mint (it would
mint a fresh key on every render); apply a clusterless render only with
`existingSecret` set.

| Value | Default | Meaning |
|---|---|---|
| `evidenceSigningKey.mint` | `true` | The chart provides and mounts the key. `false` mounts nothing (supply the key another way, e.g. inline `FARNA_CONTROL_EVIDENCE_SIGNING_KEY`). |
| `evidenceSigningKey.existingSecret` | `""` | An operator-managed Secret holding the PEM key. When set, the chart generates nothing. |
| `evidenceSigningKey.existingSecretKey` | `evidence-signing-key.pem` | The key inside `existingSecret`; it is mounted as the `evidence-signing-key.pem` file the app expects. |

**Migrating an existing install off the old evidence PVC.** An install created
before FAR-3133 has the key on the `<fullname>-evidence-key` PVC, not in a
Secret. Do **not** upgrade first: the chart fails closed rather than mint a new
key. Read the key out of the running (old) backend pod into a Secret, then point
the upgrade at that Secret. The key is never printed to the terminal:

```bash
NS=farna-control
RELEASE=farna-control
POD=$(kubectl -n "$NS" get pod -l app.kubernetes.io/component=backend \
  -o jsonpath='{.items[0].metadata.name}')
KEYFILE=$(mktemp)
kubectl -n "$NS" exec "$POD" -- \
  cat /var/lib/farna/evidence/evidence-signing-key.pem >"$KEYFILE"
kubectl -n "$NS" create secret generic farna-control-evidence-key \
  --from-file=evidence-signing-key.pem="$KEYFILE"
rm -f "$KEYFILE"
helm upgrade "$RELEASE" ./deploy/helm/farna-control -f your-values.yaml \
  --set evidenceSigningKey.existingSecret=farna-control-evidence-key
```

Every signature made with the PVC key still verifies, because the bytes are
identical. (If you prefer the chart-managed name instead of `existingSecret`, it
is `<fullname>-evidence-signing-key`; confirm it with
`kubectl -n "$NS" get secret -l app.kubernetes.io/component=evidence-signing-key`.)

**Rotation.** The chart never rotates automatically. To rotate without breaking
verification:

1. **Archive the current public key first** (old packs embed the key that signed
   them, so keeping it lets you verify them after the switch):
   `kubectl -n "$NS" exec <backend-pod> -- farna-control evidence public-key > old-public.pem`
2. **Install a new key.** Generate one with
   `openssl genpkey -algorithm ed25519 -out new.pem`, put it in a Secret
   (`kubectl -n "$NS" create secret generic farna-control-evidence-key-new --from-file=evidence-signing-key.pem=new.pem`),
   and either update the chart-managed Secret in place
   (`kubectl -n "$NS" get secret -l app.kubernetes.io/component=evidence-signing-key -o name`)
   or upgrade with `--set evidenceSigningKey.existingSecret=farna-control-evidence-key-new`.
3. **Roll the backend pods** (`kubectl rollout restart deploy/<fullname>-backend`)
   so every pod re-reads the mounted key.
4. **Verify both directions:** a NEW pack against the new public key, and an OLD
   pack against `old-public.pem`. Both verify because each pack carries the
   public key that signed it.
5. **Keep `old-public.pem`** until every pack it signed is outside your retention
   window. During the overlap (some pods still on the old key) each pack carries
   its own public key, so verification keeps working as long as both public keys
   are kept.

### Image Digest Pinning

The chart supports digest-pinned images for reproducibility:

```yaml
backend:
  image:
    repository: ghcr.io/farnalabs/farna-control/backend
    digest: sha256:abc123...  # Preferred: immutable reference
    tag: ""                   # Empty: defaults to the chart's appVersion
```

**Trade-off:** Digest pinning ensures exact image reproducibility but requires
manual updates when new images are published. Tag-based references are simpler
but may pull different images over time.

An empty `tag` resolves to the chart's `appVersion` — the released image tag
that `release-unified.yml` publishes — so the chart version and image version
move together. Set an explicit tag only to pin a different build. The chart
never defaults to the mutable `latest` tag; pass `tag: "latest"` explicitly if
you really want the newest main build.

When both are set the digest wins, and the chart renders a single image
reference (`repository@digest`) — a tag is only used when no digest is set.

### Connection URLs and Secret keys

A full chart release renders `SECRET_KEY`, `FERNET_KEY`, `DATABASE_URL`,
`DATABASE_ADMIN_URL`, `FARNA_CONTROL_SYSTEM_DATABASE_URL` and `REDIS_URL` in the
chart Secret, even when the URL values are empty, because its workloads consume
them via non-optional `secretKeyRef` entries. A missing key would leave pods in
`CreateContainerConfigError`; an empty value surfaces as a normal application
startup error instead. `REDIS_PASSWORD` is rendered when `redis.password` (or
`redis.existingSecret`) is set. A runner-only release (`saqRunnerOnly: true`)
renders only the keys its single `saq-runner` Deployment references:
`SECRET_KEY`, `FERNET_KEY`, `DATABASE_URL`, `FARNA_CONTROL_SYSTEM_DATABASE_URL`
and `REDIS_URL`; it omits `DATABASE_ADMIN_URL`, `SAQ_AUTH_USERNAME`,
`SAQ_AUTH_PASSWORD`, `REDIS_PASSWORD` and `FARNA_CONTROL_USERS`.

### Image Pull Secrets (Private GHCR Images)

The GHCR images (`ghcr.io/farnalabs/farna-control/backend`, `.../frontend`) are private.
Set `imagePullSecrets` to pull them:

```yaml
# 1. Create the secret
kubectl create secret docker-registry ghcr-secret \
  --docker-server=ghcr.io \
  --docker-username=<github-username> \
  --docker-password=<github-pat>

# 2. Reference it in values
imagePullSecrets:
  - name: ghcr-secret
```

The secret is rendered into both the ServiceAccount and every pod spec.
Public images would remove the need for this.

### Kubernetes Runtime Provider (service-account token)

By default every pod renders `automountServiceAccountToken: false`: with the
Kubernetes runtime provider off, nothing in the stack calls the Kubernetes
API, and an unmounted token keeps the blast radius of a compromised pod small
(`kubernetes:S6865`).

When you enable the Kubernetes runtime provider (`FARNA_CONTROL_KUBERNETES_ENABLED`)
so agent workspaces run as pods in your cluster, the control-plane workloads
need a namespaced credential to create, exec into and read logs from those
pods. Declare it in values instead of patching the Deployments — a `kubectl
patch` is silently reverted by the next `helm upgrade`:

```yaml
serviceAccount:
  automountServiceAccountToken: true
```

| Workload | Renders | Why |
|---|---|---|
| `backend` | `serviceAccount.automountServiceAccountToken` (default `false`) | profile tests / workspace API calls against the cluster |
| `saq-runner` | `serviceAccount.automountServiceAccountToken` (default `false`) | dispatches workspace pods — create/exec/log |
| `saq-system` | `serviceAccount.automountServiceAccountToken` (default `false`) | workspace sweep + reconciler |
| `frontend` | always `false` | static nginx SPA — never calls the API, knob does not apply |

**Security trade-off:** enabling it hands every backend/SAQ pod a bearer token
whose power is whatever RBAC is bound to the chart ServiceAccount. Keep that
grant a namespaced `Role` scoped to the workspace namespace (pods,
`pods/exec`, `pods/log`) — never a `ClusterRole`. Leave the value `false`
when the provider is off; the default is deliberately the safe one.

The full setup — provider env vars, the least-privilege Role/RoleBinding, and
the workspace-pod ServiceAccount — is in the
[Kubernetes guide](https://farna.dev/control/docs/kubernetes).

### Workspace Egress NetworkPolicy (FAR-1690, FAR-2068)

On the Kubernetes (T3) tier the runtime provider runs agent workspaces as pods.
Egress `deny_all` (profile `network_policy: none`) is **accepted** and resolves
to a **`declared`** egress posture when — and only when —
`workspaceNetworkPolicy.enabled=true`: the chart then authors a `NetworkPolicy`
selecting the workspace pods (`modulo.provider: kubernetes`) with a
deny-by-default egress rule plus an exact-target (CIDR + port) allowlist. The
cluster CNI enforces this policy; Farna Control records the posture as declared (never
an observation — Farna Control does not see network traffic).

`workspaceNetworkPolicy.enabled=false` is the default and the prerequisite in
the other direction: with it off the manifest does not exist, so the chart
injects no enforcement signal and a Kubernetes `deny_all` claim stays
fail-closed (**refused**), never declared but unenforced. A runner-only release
(`saqRunnerOnly: true`) renders no workspace NetworkPolicy for its namespace
(while `saq-runner` can still dispatch Kubernetes workspace pods when the
Kubernetes runtime is configured), so `workspaceNetworkPolicy.enabled: true`
with `saqRunnerOnly: true` fails at render rather than emitting an enforcement
signal without a manifest. Enabling the value
also sets `FARNA_CONTROL_WORKSPACE_NETWORK_POLICY=enabled` in the control-plane
ConfigMap, which is the signal the backend gates the `declared` resolution and
the provider's acceptance of an egress `none` workspace on. A `selected`-mode
egress claim (with or without an allowlist) remains **refused** in every
configuration, with a typed error naming NetworkPolicy as the remediation —
the manifest cannot express a host:port allowlist without a higher-level
controller.

```yaml
workspaceNetworkPolicy:
  enabled: true                # off by default
  allowDns: true               # permit cluster DNS (UDP/TCP 53)
  dnsNamespace: ""             # narrow the DNS rule to one namespace when set
  egressAllowlist:
    - cidr: 10.0.0.0/8
      ports:
        - protocol: TCP
          port: 5432
    - cidr: 0.0.0.0/0
      ports:
        - protocol: TCP
          port: 443
```

| Value | Default | Meaning |
|---|---|---|
| `workspaceNetworkPolicy.enabled` | `false` | Render the workspace egress NetworkPolicy and inject the `FARNA_CONTROL_WORKSPACE_NETWORK_POLICY=enabled` enforcement signal; when off, Kubernetes `deny_all` is refused; cannot be enabled with `saqRunnerOnly` |
| `workspaceNetworkPolicy.allowDns` | `true` | Permit UDP/TCP 53 so deny-by-default does not break DNS |
| `workspaceNetworkPolicy.dnsNamespace` | `""` | Namespace holding cluster DNS; when set the DNS rule's `namespaceSelector` is narrowed to it, otherwise left cluster-wide (`{}`) |
| `workspaceNetworkPolicy.egressAllowlist` | `[]` | Exact-target egress entries: `{cidr, ports: [{protocol, port}]}` |

Allowlist entries are validated at render: `protocol` must be TCP/UDP/SCTP
(case-insensitive) and `port` must be in 1-65535, so typos fail fast instead of
being silently rejected by the API server.

**Posture and prerequisites.** Farna Control authors the manifest and the cluster CNI
enforces it; Farna Control records that as a **`declared`** egress posture (never an
observation — Farna Control does not see network traffic). This requires a CNI that
enforces NetworkPolicy (e.g. Calico, Cilium); `kindnet` (kind's default) does
not, so a policy applied there proves nothing. A NetworkPolicy cannot express a
hostname — resolve targets to CIDRs before listing them — and some CNIs silently
drop fragmented traffic under NetworkPolicy, a CNI limitation this manifest
cannot express.

## EKS Deployment

See `values.eks.example.yaml` for a validated EKS configuration using AWS managed services (RDS, ElastiCache, ALB). It points `backend.admin.existingSecret` at a Secret holding the first admin, so create that Secret (from AWS Secrets Manager or directly) before installing:

```bash
kubectl create secret generic farna-control-admin \
  --from-literal=FARNA_CONTROL_USERS='admin@example.com:your-strong-password'
```

```bash
# Deploy (SECRET_KEY, FERNET_KEY and SAQ auth are mandatory — see Required Values)
helm install farna-control ./deploy/helm/farna-control \
  -f deploy/helm/farna-control/values.eks.example.yaml \
  --set postgres.password=<rds-password> \
  --set backend.env.SECRET_KEY=$(openssl rand -base64 32) \
  --set backend.env.FERNET_KEY=$(python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())") \
  --set backend.env.SAQ_AUTH_USERNAME=admin \
  --set backend.env.SAQ_AUTH_PASSWORD=<saq-auth-password>
```

## Local Development (kind)

```bash
# Create kind cluster
kind create cluster --name farna-control-dev

# Deploy with embedded Redis (the operator provisions the admin role; the chart creates the app and system roles)
helm install farna-control ./deploy/helm/farna-control \
  --set redis.embedded=true \
  --set redis.password=replace-with-a-development-password \
  --set postgres.host=host.docker.internal \
  --set postgres.password=changeme \
  --set postgres.username=farna_control_app \
  --set postgres.adminUsername=modulo \
  --set backend.env.SECRET_KEY=dev-secret-key-not-for-production-32b! \
  --set backend.env.FERNET_KEY=dev-fernet-key-not-for-production-32b!! \
  --set backend.admin.users="admin@example.com:admin" \
  --set backend.env.SAQ_AUTH_USERNAME=admin \
  --set backend.env.SAQ_AUTH_PASSWORD=admin
```

## Upgrade

```bash
helm upgrade farna-control ./deploy/helm/farna-control \
  -f deploy/helm/farna-control/values.yaml
```

## Migrations (single owner)

Migrations run **once**, from a Helm **pre-install / pre-upgrade hook Job**
(`<release>-migrate`), before any workload rolls. The Job runs the same runner
the product uses — `python -m farna.db.bootstrap_role` then `alembic upgrade
heads` — with `SET lock_timeout` and `SET statement_timeout` applied to its
libpq connections (via `PGOPTIONS`). `alembic upgrade heads` takes the product's
existing migration advisory lock (`pg_try_advisory_lock(72001, 1)`), so two runs
can never overlap. If the database is **ahead** of the Job's image (a rollback to
an older release), the Job asks the shared alignment guard in report mode and
**skips** the migration, exiting 0 so the pre-upgrade hook succeeds and the older
pods serve the newer schema instead of aborting with "Can't locate revision
identified by <N>".

When `migration.enabled` is true (the default), every workload is given
`FARNA_CONTROL_SKIP_BOOT_MIGRATION=1`, so the Job is the **only** Alembic
migrator — a pod never migrates on boot. Helm runs the hook Job and waits for it
to complete before it touches the release's workloads, which is what makes the
ordering a guarantee rather than a hope. A fresh install migrates through the
**pre-install** hook (Helm does not run pre-upgrade on install).

| Value | Default | Meaning |
|---|---|---|
| `migration.enabled` | `true` | Render the Job and set the workloads' skip env. `false` = migrate on boot as before (e.g. an external migrator owns the schema). |
| `migration.image.*` | backend image | The image the Job runs; empty `tag` resolves to the chart `appVersion`. |
| `migration.lockTimeoutSeconds` | `60` | Per-statement lock wait bound (`-c lock_timeout`). |
| `migration.statementTimeoutSeconds` | `1500` | Per-statement bound (`-c statement_timeout`). Must stay below `migration.activeDeadlineSeconds` (`1800`) so Postgres fails a runaway statement with a legible timeout before Kubernetes kills the Job. |
| `migration.backoffLimit` | `2` | Job retries for a transient connection failure at start. |
| `migration.hookDeletePolicy` | `before-hook-creation,hook-succeeded,hook-failed` | Helm hook delete policy for the Job. The default deletes it on success (`hook-succeeded`) and on failure (`hook-failed`) so a fresh-install plaintext Job spec — which carries the DB URL because the release Secret does not exist yet at pre-install — never lingers for a reader who can `get jobs` but not `get secrets`; the kind lifecycle test overrides it to keep the completed Job for its ordering check. |
| `migration.snapshot.enabled` | `true` | Run the shared FAR-2667 pre-upgrade snapshot helper in the migration Job before Alembic. The Job uses `DATABASE_ADMIN_URL`, skips pristine/already-at-head databases, and fails before migration when the disk guard cannot fit the dump. Set false only when an external migration owner provides its own recovery point. |
| `migration.snapshot.existingClaim` | `""` | Operator-managed PVC to mount for snapshots. Use this for GitOps, clusters without a default StorageClass, or an operator-managed claim. The claim must be writable by uid/fsGroup 1000. Empty uses the chart-created `<fullname>-snapshots` claim, mounted on install and upgrade. |
| `migration.snapshot.size` | `10Gi` | Requested size for the chart-created snapshot PVC. Size it for `max(2 GiB, 1.25 x pg_database_size)` plus the retained snapshots. The Job refuses before migrating if free space is insufficient. |
| `migration.snapshot.storageClass` | `""` | StorageClass for the chart-created claim; empty uses the cluster default. |
| `migration.snapshot.accessModes` | `[ReadWriteOnce]` | Access modes for the chart-created claim. The migration Job is the only writer. |
| `migration.snapshot.mountPath` | `/backups` | Mount path used as `FARNA_CONTROL_SNAPSHOT_DIR` inside the migration Job. |

Costs and limits: a failed migration or failed snapshot fails the hook, so the
release aborts before any pod is rolled. The snapshot is written by the single
migration Job, not by backend or worker pods, and it uses the database owner
connection (`DATABASE_ADMIN_URL`) rather than the NOBYPASSRLS application role.
The disk guard requires at least `max(2 GiB, 1.25 x pg_database_size)` free plus
the bytes of retained snapshots; retention keeps the two newest verified dumps
plus the newest dump of the database's current schema (at most three). Size the
claim for those retained snapshots plus restore headroom: `farna-control
restore` needs about 2x the dump size free on the measured filesystem and writes
one pre-restore safety dump, so a claim sized only to the snapshot guard can be
too small to restore from. `storageClass` and `accessModes` are immutable after
the claim is created, and increasing `size` needs a StorageClass that allows
expansion; to change any of them, create a replacement claim and set
`migration.snapshot.existingClaim`.
The PVC
is separate from Postgres and has `helm.sh/resource-policy: keep`, so it survives
`helm rollback` and `helm uninstall` until an operator deletes it. The chart
creates that claim as a pre-install / pre-upgrade hook at weight -20 only while
it does not exist (lookup-gated), so it is available to the migration Job on
every install and upgrade, including a fresh install and the first upgrade of a
release installed before this chart version; once it exists, Helm manages it as
an ordinary resource and never recreates it. The Job mounts the claim on install
too: a pristine fresh install takes no dump (the helper skips it), while an
install against an already-populated database still gets a pre-migration
snapshot. Set `existingClaim` to use an operator-managed claim (for example
with GitOps). See [Recovering from a failed migration
(Kubernetes)](#recovering-from-a-failed-migration-kubernetes).

### Recovering from a failed migration (Kubernetes)

Kubernetes is controller-managed, so recovery is not a single-node restore. The
migration Job's snapshot is the recovery point; `helm rollback` is only the code
half of the recovery.

**What the snapshot is and where it lives.**

- The migration Job takes it before `alembic upgrade heads` on every install
  and upgrade, only when a migration is pending and the database is not
  pristine. It runs as the owner role (`DATABASE_ADMIN_URL`), never the
  NOBYPASSRLS application role.
- It is written to the snapshot PVC (`<fullname>-snapshots`, or
  `migration.snapshot.existingClaim`) at `migration.snapshot.mountPath`
  (`/backups`). This is a separate PVC from the database, so restoring does not
  depend on the database volume. The Job log prints the verified path while it
  runs, e.g.
  `Pre-upgrade snapshot verified: /backups/pre-upgrade-dump-0.4.10-20261222-101500`;
  the default `migration.hookDeletePolicy` deletes the Job on both success and
  failure, so list the claim with the recovery pod in step 1 below (or run with
  `--set migration.hookDeletePolicy=before-hook-creation` to keep the Job).
- Each snapshot directory contains `database.sql`, `manifest.json` and
  `backup-info.json`. Retention keeps the two newest verified snapshots plus the
  newest snapshot of the database's current schema (at most three).
- If the claim lacks room, the Job fails at the disk guard **before** Alembic
  runs and prints the refusal; the database stays at its previous revision. The
  default `migration.hookDeletePolicy` deletes the failed Job and its log, so to
  read the refusal run the upgrade with
  `--set migration.hookDeletePolicy=before-hook-creation` (on an upgrade the Job
  reads its URLs from the Secret, so the retained spec carries no plaintext
  password). Free space (delete old snapshots from the claim), expand the claim
  where the StorageClass allows it, or create a larger claim and set
  `migration.snapshot.existingClaim`, then retry the upgrade.

**What `helm rollback` does and does not do.**

- It restores the release's Kubernetes objects (Deployments, ConfigMaps, and so
  on) to the target revision and starts those pods.
- It does **not** restore database data or schema, and it does **not** run the
  pre-upgrade migration Job (that hook is `pre-install,pre-upgrade` only). The
  database stays at whatever revision it reached; an ADR-072 previous image
  boots, skips the migration it does not own and serves the newer schema, so
  rolling back alone is not a data recovery.
- It does not delete the snapshot PVC (`helm.sh/resource-policy: keep`).

**Order: stop writers, restore the snapshot, roll back (or scale up), verify.**

In the commands below, `<fullname>` is the chart's fullname: `<release>` when
the release name contains `farna-control` (for example a release named
`farna-control`), otherwise `<release>-farna-control`; with `fullnameOverride`
or `nameOverride` set, read it from the rendered chart (`helm get manifest`).
`<mount-path>` is `migration.snapshot.mountPath` (default `/backups`).
`<restore-image>` is the failed release's migration image (`migration.image`,
which is the backend image by default). Add the release's `imagePullSecrets`
entry to both recovery pods when the registry is private.

1. **Find the snapshot and the target revision.** The migration Job log prints
   the verified path while it runs, but the default `migration.hookDeletePolicy`
   includes `hook-failed`, so Helm deletes a failed Job and its log. List the
   snapshot claim instead (the directory is named
   `pre-upgrade-dump-<version>-<timestamp>`):

   ```bash
   kubectl -n <namespace> apply -f - <<'YAML'
   apiVersion: v1
   kind: Pod
   metadata:
     name: farna-snapshot-list
   spec:
     restartPolicy: Never
     automountServiceAccountToken: false
     imagePullSecrets:
       - name: <your-image-pull-secret>  # omit when the backend image is public
     securityContext:
       runAsNonRoot: true
       runAsUser: 1000
       runAsGroup: 1000
       fsGroup: 1000
       seccompProfile:
         type: RuntimeDefault
     containers:
       - name: list
         image: <restore-image>
         command: ["sh", "-c", "ls -1 <mount-path>/pre-upgrade-dump-*"]
         securityContext:
           allowPrivilegeEscalation: false
           readOnlyRootFilesystem: true
           capabilities:
             drop: ["ALL"]
         volumeMounts:
           - name: snapshots
             mountPath: <mount-path>
             readOnly: true
           - name: tmp
             mountPath: /tmp
     volumes:
       - name: snapshots
         persistentVolumeClaim:
           claimName: <fullname>-snapshots
       - name: tmp
         emptyDir: {}
   YAML
   kubectl -n <namespace> wait --for=jsonpath='{.status.phase}'=Succeeded pod/farna-snapshot-list --timeout=5m
   kubectl -n <namespace> logs farna-snapshot-list
   kubectl -n <namespace> delete pod farna-snapshot-list
   ```

   If the claim name is `migration.snapshot.existingClaim`, mount that claim
   instead. Find the last healthy revision with `helm history <release> -n <namespace>`.

2. **Stop every writer.** A restore drops and recreates the `public` schema, so
   no pod may be writing while it runs. Record the current replica counts, then
   scale the release's workloads to zero:

   ```bash
   kubectl -n <namespace> get deploy -l app.kubernetes.io/instance=<release> \
     -o custom-columns=NAME:.metadata.name,REPLICAS:.spec.replicas
   kubectl -n <namespace> scale deploy \
     -l app.kubernetes.io/instance=<release> --replicas=0
   kubectl -n <namespace> delete pod \
     -l app.kubernetes.io/component=migrate --ignore-not-found
   kubectl -n <namespace> get pods -l app.kubernetes.io/instance=<release>
   ```

   Confirm the application pods are gone before restoring; delete any retained
   failed migration Job pod (after reading its log) so it cannot hold the
   snapshot claim.

3. **Restore the snapshot into the Postgres service.** Run the release image
   as a one-off pod that mounts the snapshot claim read-write and reads only
   the Secret keys it needs (never put the owner password in a command line). This is the same `farna-control restore` command the compose
   path runs:

   ```bash
   kubectl -n <namespace> apply -f - <<'YAML'
   apiVersion: v1
   kind: Pod
   metadata:
     name: farna-snapshot-restore
   spec:
     restartPolicy: Never
     automountServiceAccountToken: false
     imagePullSecrets:
       - name: <your-image-pull-secret>  # omit when the backend image is public
     securityContext:
       runAsNonRoot: true
       runAsUser: 1000
       runAsGroup: 1000
       fsGroup: 1000
       seccompProfile:
         type: RuntimeDefault
     containers:
       - name: restore
         image: <restore-image>
         command:
           - farna-control
           - restore
           - <mount-path>/pre-upgrade-dump-<version>-<timestamp>
           - --yes
           - --verify-target-schema
           - --safety-dump-dir
           - <mount-path>
         env:
           - name: FARNA_CONTROL_DB
             value: "postgres"
           - name: DATABASE_ADMIN_URL
             valueFrom:
               secretKeyRef:
                 name: <fullname>-secrets
                 key: DATABASE_ADMIN_URL
           - name: DATABASE_URL
             valueFrom:
               secretKeyRef:
                 name: <fullname>-secrets
                 key: DATABASE_URL
           - name: SECRET_KEY
             valueFrom:
               secretKeyRef:
                 name: <fullname>-secrets
                 key: SECRET_KEY
           - name: FERNET_KEY
             valueFrom:
               secretKeyRef:
                 name: <fullname>-secrets
                 key: FERNET_KEY
         securityContext:
           allowPrivilegeEscalation: false
           readOnlyRootFilesystem: true
           capabilities:
             drop: ["ALL"]
         volumeMounts:
           - name: snapshots
             mountPath: <mount-path>
           - name: tmp
             mountPath: /tmp
     volumes:
       - name: snapshots
         persistentVolumeClaim:
           claimName: <fullname>-snapshots
       - name: tmp
         emptyDir: {}
   YAML
   kubectl -n <namespace> wait --for=jsonpath='{.status.phase}'=Succeeded pod/farna-snapshot-restore --timeout=15m
   kubectl -n <namespace> logs farna-snapshot-restore
   kubectl -n <namespace> delete pod farna-snapshot-restore
   ```

   The pod takes only the Secret keys `farna-control restore` needs: the two
   database URLs plus `SECRET_KEY` and `FERNET_KEY` for the settings loader and
   credential check. It never mounts the whole application Secret.
   `--verify-target-schema` accepts a target the failed upgrade migrated past
   the snapshot, but the restore pod must run the image of the release that took
   the snapshot (the failed upgrade's migration image), because its migration
   tree must recognise the newer target revision. The restore writes its
   pre-restore safety dump into `<mount-path>` (a `pre-restore-dump-*`
   directory); delete that directory after a successful restore. Its disk
   pre-flight requires about 2x the dump size free on the measured filesystem
   (the snapshot claim when the database's own filesystem is not visible from
   the pod), so size the claim for that headroom plus the retained snapshots and
   the safety dump; pass `--target-fs` only when a path on the database volume
   is mounted in the pod. The restore leaves the application stopped. If the
   claim name is `migration.snapshot.existingClaim`, mount that claim instead.

4. **Return to the previous release.** Roll the release back to the revision
   that owns the restored schema (or scale the still-current release back up if
   the upgrade never created a new revision):

   ```bash
   helm rollback <release> <previous-revision> -n <namespace> --wait --timeout 15m
   ```

   Rollback restores the previous Deployment specs, but it does not touch the
   restored database and does not undo a manual scale-to-zero (the replica count
   is identical in both revisions, so Helm's three-way merge leaves the live
   zero in place). Scale each Deployment back to the counts recorded in step 2:

   ```bash
   kubectl -n <namespace> scale deploy <deployment> --replicas=<recorded-count>
   ```

   If the release was not replaced, scale the existing workloads back up the
   same way instead of rolling back.

5. **Verify.** Confirm the schema is the snapshot's revision, the pods are
   Ready, and the API reports the previous version and healthy readiness:

   ```bash
   kubectl -n <namespace> exec deploy/<fullname>-backend -- \
     python -c 'import os, psycopg; c=psycopg.connect(os.environ["DATABASE_ADMIN_URL"].replace("postgresql+asyncpg://","postgresql://")); print(c.execute("select version_num from alembic_version").fetchall())'
   kubectl -n <namespace> rollout status deploy/<fullname>-backend --timeout=10m
   kubectl -n <namespace> port-forward svc/<fullname>-backend 8000:8000 &
   curl -s http://127.0.0.1:8000/healthz/ready | python -m json.tool
   curl -s http://127.0.0.1:8000/api/v1/deployment | python -m json.tool
   ```

   Expected: the `alembic_version` row matches the snapshot's
   `schema_heads`, and `/healthz/ready` reports `ok` (or `degraded` with
   `schema_alignment` while an older pod serves a newer schema) and the
   intended `version`.

**Limits.** The snapshot PVC survives `helm rollback` and `helm uninstall`, but
it lives in the cluster: deleting the namespace or losing the cluster loses it.
Keep off-cluster backups (`farna-control backup`) as well. If
`migration.snapshot.enabled` is false, or the Job failed before taking a
snapshot, restore from that out-of-band backup instead. The kind rehearsal
`scripts/helm-snapshot-rehearsal.sh` proves the snapshot-before-migration and
restore chain against a real Postgres pod; it does not prove a specific
StorageClass, an external managed database, or a full two-replica application
rollback (see Validation Status).

### Rollout and drain

Each workload is sized to its own shutdown:

| Workload | `terminationGracePeriodSeconds` | `minReadySeconds` | `preStop` | Strategy |
|---|---|---|---|---|
| backend | 60 | 10 | sleep 10 | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` |
| frontend | 30 | 5 | sleep 5 | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` |
| saq-runner | 180 | 0 | — | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` |
| saq-system | 180 | 0 | — | RollingUpdate, `maxSurge 1` / `maxUnavailable 0` |

The SAQ grace (180 s) sits above SAQ's own shutdown ceiling (30 s job-drain
grace + 60 s cancellation hard deadline) plus the FAR-1627 handback, mirroring
the Fly shape (140 s drain against a 180 s `kill_timeout`).

`saq-runner` and `saq-system` expose a worker readiness probe (`GET
/healthz/worker` on the `http-worker` port 8082, enabled by
`FARNA_CONTROL_WORKER_READY_PORT=8082`). The worker answers 200 only once its
own SAQ heartbeat is registered in Redis (503 while starting/draining or when
the check cannot read Redis), and refreshes that heartbeat every 10 s until it
exits. Combined with `maxSurge 1` / `maxUnavailable 0`, the old worker stays
serving until the replacement's heartbeat exists, so a graceful replacement
never leaves the gating `runs` queue confirmed-empty and `/healthz/ready` stays
200 (FAR-3492). The backend readiness probe also waits for the one-time API
contract index build to finish off the event loop, so a freshly Ready backend
pod serves its first `/api/v1/...` request without a multi-second event-loop
stall (FAR-3492).

`saq-system` runs **two pods** by default (FAR-3338) with `maxSurge 1` /
`maxUnavailable 0`. The default replica count of two is deferred topology design
evidence (PKG-10), not a Beta or v1 supported topology; the per-loop guarantees
below are why two `saq-system` pods are mechanically safe in the rehearsal.
Every system cron is `unique=True` (SAQ dedupes on the fleet-wide
`cron:<function>` key, pinned by `backend/tests/unit/test_saq_worker.py`),
`dispatcher_reconcile` takes a Redis single-flight lease (FAR-3149), and
startup cron reconciliation preserves active/queued/due/retry registrations and
atomically replaces a stale future schedule with the current expression
(FAR-3338). A second replica booting mid-cron therefore neither clears the
active job's dedupe key, drops a pending retry, nor lets a peer on the old
expression re-add a stale schedule. The per-loop safety table and the
concurrency tests are in
[docs/operations/topology.md](../../../docs/operations/topology.md); never add a
non-unique system cron or raise this replica count without those invariants.

The backend and frontend each default to **two pods** with `maxSurge 1` /
`maxUnavailable 0`, so a rollout brings the replacement pod up before the old
one is removed and may run a third (surge) pod. The shared evidence Secret is
what makes the backend surge pod schedulable on another node; the old
ReadWriteOnce evidence PVC could not be mounted twice across nodes and
deadlocked the rollout. The frontend is a static nginx SPA, so its two-pod roll
and PDB need no shared state; it also keeps
the previous release's hashed assets in the new image for one release window so
an open tab can finish loading after a roll.

A `PodDisruptionBudget` (`pdb.minAvailable`, default 1) is rendered **only for a
workload running two or more pods** — backend and `saq-system` by default. At
two pods it permits one eviction (so a node drain can proceed) while another pod
stays Ready. A one-pod PDB would protect nothing real and would block every
node drain (the only pod could never be evicted), so it is deliberately absent
at one pod.

### Chart lifecycle test

`scripts/helm-lifecycle-test.sh` (wired into
`.github/workflows/helm-lifecycle.yml`) installs, upgrades, rolls back and drains
the chart in a throwaway 2-node kind cluster, using tiny stub images and a
stub migration command so it is fast and hermetic. It also proves the FAR-3133
properties in the real cluster, not just in `helm template`:

- the evidence signing key Secret is a valid Ed25519 key, is generated once, and
  hashes identically across install, upgrade and rollback (a signature made
  before an upgrade still verifies, because the key bytes are unchanged);
- the Secret mounts and reads identically on **both** nodes (the property the
  RWO PVC could not provide), and the mounted file is read-only with a
  restrictive mode;
- a **two-pod roll** (backend and `saq-system` 1 -> 2 pods, v1 -> v2)
  with a live request loop against the backend Service produces zero connection
  errors and zero 5xx, peaks at three backend pods (`maxSurge 1`), leaves two
  ready `saq-system` pods, runs the migration once (single owner), and leaves a
  PDB for each workload that permits a drain (stub images — this proves the
  chart/rollout mechanics, not SAQ cron concurrency; that is covered by
  `backend/tests/integration/saq/test_two_system_workers.py`);
- deleting the Secret and upgrading **fails closed** rather than minting a new
  identity.

Run it locally with:

```bash
bash scripts/helm-lifecycle-test.sh          # build images, test, delete cluster
bash scripts/helm-lifecycle-test.sh --keep   # leave the cluster for debugging
```

### Runner replica rehearsal (kind)

`scripts/helm-runner-replicas-test.sh` (delegating to
`deploy/kind/verify_helm_runner_replicas.py`, wired into
`.github/workflows/helm-runner-replicas.yml`) exercises two real `saq-runner`
pods on the chart against one runs queue and one Docker engine in a throwaway
three-node kind cluster (one control-plane and two workers). It has four modes:

- **`socket-proxy` (default):** builds the backend and frontend images from the
  checkout, installs real Postgres and Redis in the cluster plus a test-only
  privileged Docker-in-Docker engine (`docker:28-dind`, digest-pinned) paired
  with the digest-pinned filtered `docker-socket-proxy` image in the same pod.
  The engine listens only on a Unix socket shared with that proxy; the proxy is
  exposed to the release namespace under the supported
  `docker-socket-proxy:2375` name. This mode also runs the crash-induced
  workspace-orphan proof.
- **`tls`:** runs a TLS-only Docker engine (`--tlsverify` on port 2376, with a
  generated CA, server certificate and client certificate, no socket proxy and
  no cleartext TCP listener), creates the chart's `docker.tls.existingSecret`,
  and installs the chart with `docker.tls.enabled=true` and
  `FARNA_CONTROL_DOCKER_HOST=tcp://docker-tls-engine:2376` on all three
  workloads, with no `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT`.
- **`distinct-engines`:** installs two releases of the chart in separate
  namespaces against two separate privileged Docker-in-Docker engines and two
  filtered socket proxies: the primary `farna-control` release (a
  `saqSystem` reconciler, backend, frontend and one runner) and a
  `saqRunnerOnly` `farna-control-runner-b` release (one runner and no other
  workload). Both releases share the cluster's single Postgres and Redis, the
  `runs` queue and the deployment machine id. Each namespace has its own
  `docker-socket-proxy` Service, so both runners configure the supported
  `tcp://docker-socket-proxy:2375` endpoint while resolving it to a different
  engine; the two runner pods are pinned to the two worker nodes with
  `saqRunner.nodeSelector` and each runner's engine probe reports the distinct
  engine ID of the engine pod behind its Service. Each runner uses
  `SAQ_WORKER_CONCURRENCY=1` so the shared org cap of two is reached by one
  concurrent run on each engine.
- **`separate-hosts`:** the two-host topology over two explicit SSH targets
  (`--host-a`, `--host-b`). Both machines must be Linux hosts with
  `/etc/machine-id`, a local Docker daemon and a **clean** repository checkout
  at the same git commit and tree (`git status --porcelain` must be empty and
  `git rev-parse --verify HEAD` and `git rev-parse HEAD^{tree}` must match on
  both hosts). Each host creates its own kind cluster with its own Docker
  daemon and its own privileged Docker-in-Docker engine. Host A runs the
  primary `farna-control` release and the shared Postgres and Redis (exposed as
  NodePort Services through kind host-port mappings bound to Host A's
  advertised IP literal). Host B runs only a `saqRunnerOnly`
  `farna-control-runner-b` release, configured to reach Host A's Postgres and
  Redis through Host A's advertised address and mapped ports, while Host A's
  backend reaches Host B's filtered socket proxy through a NodePort on Host B.
  Both hosts build the backend and frontend images; the harness records each
  host's git HEAD SHA, tree digest, clean status and the actual built
  backend/frontend Docker image IDs, and refuses to continue unless both
  checkouts are clean with identical HEAD and tree digests. The built backend
  and frontend Docker image IDs are recorded as observations and need not
  match because independent builds on two hosts are not bit-reproducible. Both runner
  pods keep `FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375` in their
  own cluster, both use the same `FARNA_CONTROL_RUNNER_MACHINE_ID`, and both
  releases share one `runs` queue. Same-host and loopback endpoints are
  refused before any cluster command runs; after the SSH probes the harness
  also refuses non-Linux hosts and two endpoints that report the same
  `machine-id` or the same Docker daemon id. Both kind clusters are deleted in
  the harness teardown even when a phase fails (pass `--keep` to leave them in
  place for debugging, which records `teardown: kept`). Host-port mappings bind
  only the advertised IP literal rather than `0.0.0.0`; the mapped NodePorts
  still bind cluster-wide inside each kind cluster, and Redis has no password,
  so run this proof only on a private or tailnet network with an external
  firewall boundary. Blank `--host-a-address` or `--host-b-address` uses the
  SSH host part only when that host part is itself an IP literal; a hostname
  needs an explicit address, and shorthand or non-canonical IPv4 literals are
  canonicalized to one form. The executable harness and its unit tests exist,
  but this mode has **not yet been run live** because no second independent
  Docker host is available to the local or CI environment (see "What this proof
  does and does not establish").

Both single-release modes create the dedicated workspace bridge and load
`bash:5.2` into the engine, then install the chart with
`saqRunner.replicaCount: 2`, a required pod anti-affinity on
`kubernetes.io/hostname`, and a real organisation, environment profile,
pipeline and four runs behind an org cap of two. They queue the runs, let the
deployed `saq-system` dispatcher cron recover the capacity-parked rows, inject
an old orphan workspace container from a runner pod and a foreign-machine-id
container, wait for the deployed `saq-system` reconciler to run, and clean up
any injected container that remains.

The rehearsal asserts from observed state:

- the cluster has three nodes and the two `saq-runner` pods are Running and
  Ready on two distinct `nodeName` values;
- two distinct worker identities register in Redis and consume jobs;
- peak live dispatch markers and peak concurrent workspace containers reach
  and never exceed the org cap of two; one attempt is durably recorded as
  `capacity.org` reset and the parked rows are reclaimed;
- every run receives exactly one workspace container create, has one completed
  attempt, and reaches `complete`, so no run is double-executed;
- every workspace container attaches only to the dedicated workspace bridge,
  every recorded container-create label equals the expected deployment identity
  `helm-replica-proof`, and none remain after completion;
- no dispatch marker remains once the runs are terminal;
- a denied Docker API call (`GET /networks`) through the proof proxy returns
  HTTP 403 in socket-proxy mode and is recorded in the evidence, proving the
  proxy filter is active;
- the injected orphan carrying the deployment machine-id label and an expired
  creation marker is destroyed by the deployed `saq-system` reconciler (the
  Redis reconciler stats record the sweep and its destroyed orphan), the
  foreign-machine-id container survives, and zero injected containers remain
  after cleanup.

TLS mode additionally asserts:

- the chart renders and mounts the TLS Secret into `backend`, both `saq-runner`
  pods and `saq-system` at `/etc/docker/certs` with `DOCKER_TLS_VERIFY=1` and
  `DOCKER_CERT_PATH=/etc/docker/certs`, and no insecure-endpoint escape hatch;
- a verified TLS request to the engine's `/version` returns HTTP 200 with the
  Docker version; a request without the chart-mounted client certificate, a
  request that does not trust the proof CA, and a cleartext HTTP request are all
  rejected;
- the same capacity, at-most-once workspace creation, workspace network/label,
  cleanup and injected orphan reclamation assertions hold over the TLS endpoint.

Distinct-engines mode asserts:

- the two runner pods are Running and Ready on two distinct `nodeName` values,
  one in each release namespace, each release's configured
  `FARNA_CONTROL_DOCKER_HOST` is the supported
  `tcp://docker-socket-proxy:2375`, and each runner's engine probe reports a
  different engine ID matching the engine pod behind that namespace's Service;
- the secondary release runs only the `saq-runner` Deployment and pod and the
  primary namespace holds the only `saq-system`;
- both filtered proxies reject a `GET /networks` probe with HTTP 403;
- the shared org cap of two is reached and never exceeded across the two
  engines (peak live dispatch markers 2, peak concurrent workspace containers
  2), each run has exactly one workspace-container create and one completed
  attempt, two runs are created on each engine, every workspace uses the
  dedicated bridge and shared machine-id label, and zero workspace containers
  remain on either engine after completion;
- the primary reconciler destroys the injected exhausted-orphan container on
  its own engine while the foreign-machine-id container survives, and an
  expired shared-machine-id container plus a foreign-machine-id container
  injected on the second engine both survive the same sweep (endpoint-scoped
  reconciler: the primary release's reconciler cannot reach or delete on the
  second engine's Docker endpoint) before the harness cleans them up.

The separate-hosts mode is designed to additionally observe, given two
hosts:

- both hosts are Linux and have the same clean checkout revision and tree
  (identical git HEAD SHA and tree digest; dirty checkouts are refused); built
  backend and frontend Docker image IDs are recorded as observations and need
  not match across independent builds;
- the two endpoints report distinct `machine-id` values and distinct host
  Docker daemon ids, and the two clusters report distinct Docker engine ids;
- each runner pod is pinned to its own host's cluster worker node, each release
  namespace holds only its own workloads (`saqRunnerOnly` secondary release
  runs one `saq-runner` Deployment and no other workload), and both runner pods
  carry the shared deployment machine id;
- each runner pod's engine probe reports the engine id owned by its own host
  and the primary backend's peer probe reaches Host B's proxy over Host B's
  advertised address;
- two runs are created on each host's engine, the shared org cap of two is
  reached and never exceeded, each of the four runs has one workspace create
  and one completed attempt, and zero workspace containers remain on either
  engine;
- the primary reconciler destroys an injected expired shared-machine-id orphan
  on Host A's engine while a foreign-machine-id container survives; a shared
  machine-id orphan and a foreign-machine-id container injected on Host B's
  engine both survive the same sweep before harness cleanup.

It does not claim a live result until an evidence artifact from two real hosts
exists.

Crash proof (socket-proxy mode) additionally:

- seeds a real single-run pipeline whose node runs long enough to observe its
  workspace container, confirms the container's run and machine-id labels and
  that its SAQ job is hosted by one of the two runner pods, then force-deletes
  that runner pod (`--grace-period=0 --force`) mid-run;
- confirms the workspace container survives the runner pod deletion as an
  abandoned container; the harness terminalizes the run row and revokes its
  per-run API keys so the separate run-seal sweep cannot race the orphan
  reconciler;
- records a foreign-machine-id container and waits for the deployed
  `saq-system` reconciler to destroy the crash-abandoned workspace only after
  the configured 300s grace age (observed reclamation age 513.8s on the next
  five-minute reconciler tick; reconciler stats `scanned: 1`,
  `orphans_destroyed: 1`); the foreign-machine-id container survives and zero
  proof containers remain after cleanup.

The engine is never exposed over cleartext TCP in either mode (TLS mode uses
port 2376 only; socket-proxy mode's engine listens only on a Unix socket behind
the filtered proxy). In socket-proxy mode the filtered `docker-socket-proxy`
container runs the compose allowlist (containers, exec, images,
ping/version/info) plus `EVENTS=1` for the rehearsal's container-create observer,
with no other widening; archive/change/export/logs/top are denied (`ALLOW_*` =
0) and a denied `GET /networks` probe through the proof proxy returns HTTP 403.
The test fixture is a throwaway kind cluster and this is a test topology, never
a chart default; production operators must use a TLS-protected remote engine or
the same private filtered socket proxy pattern.

Run it locally (kind cluster with more than one node; allow for the five-minute reconciler tick and, in
socket-proxy mode, the 300s orphan grace age for the crash proof):

```bash
scripts/helm-runner-replicas-test.sh --evidence-dir /tmp/helm-runner-replicas-evidence
scripts/helm-runner-replicas-test.sh --mode tls --evidence-dir /tmp/helm-runner-tls-evidence
scripts/helm-runner-replicas-test.sh --mode distinct-engines --evidence-dir /tmp/helm-runner-distinct-engines-evidence
```

The separate-hosts mode requires two Linux machines that each have a clean
repository checkout at the **same clean checkout revision and tree** (the
harness refuses dirty checkouts and mismatched git HEAD SHAs or tree digests;
built image IDs are recorded as evidence but need not match across independent
builds), `kind`, `kubectl`, `helm`, `docker` and SSH access from the machine
running the harness. Both advertised addresses must be IP literals so the kind
host-port mappings bind only those interfaces; a blank `--host-a-address` or
`--host-b-address` uses the SSH host part only when that host part is itself an
IP literal (a hostname needs an explicit IP address), and shorthand or
non-canonical IPv4 literals are canonicalized to one form. Host A must be
reachable from Host B on the mapped Postgres (15432) and Redis (16379) ports,
and Host B must be reachable from Host A on the mapped peer proxy port
(22375). The mapped Postgres/Redis NodePorts bind cluster-wide in kind and
Redis is unauthenticated, so keep both hosts on a private or tailnet network
with a firewall boundary. Run (add `--keep` to leave both clusters for
debugging):

```bash
python3 deploy/kind/verify_helm_runner_replicas.py \
  --mode separate-hosts \
  --host-a user@host-a.example --host-b user@host-b.example \
  --host-a-address 10.0.0.10 --host-b-address 10.0.0.11 \
  --host-a-repo /path/to/farna-control --host-b-repo /path/to/farna-control \
  --host-a-ssh-port 22 --host-b-ssh-port 22 \
  --cluster-name helm-runner-separate-hosts-proof \
  --evidence-dir /tmp/helm-runner-separate-hosts-evidence
```

CI runs the three kind-hosted modes as separate jobs (`runner-replicas`,
`runner-tls` and `runner-distinct-engines`) in
`.github/workflows/helm-runner-replicas.yml`. The separate-hosts mode has its
own dispatch-only workflow `.github/workflows/helm-runner-separate-hosts.yml`
(workflow_dispatch only, required host and checkout inputs, fixed concurrency
group with `cancel-in-progress: false`). It requires the repository secrets
`SEPARATE_HOSTS_SSH_KEY` and `SEPARATE_HOSTS_KNOWN_HOSTS`; the latter must
contain plain pinned `known_hosts` entries for both hosts, which the workflow
writes to `$HOME/.ssh/known_hosts` with mode 600 and the harness verifies with
`StrictHostKeyChecking=yes` (never `StrictHostKeyChecking=no`). The workflow
validates every input through `scripts/helm_runner_separate_hosts_ci.py` before
any SSH use, refuses missing or unpinned key material, and deliberately carries
no remote cluster-deletion step: the harness owns both clusters and tears them
down only when it proved ownership. It has not been run in CI because the
secrets and two reachable Linux hosts are not provisioned.
Observed locally on dev-1 2026-12-23 (including image builds): socket-proxy mode
905s (15m) and TLS mode 488s (8m); distinct-engines mode observed on dev-1
2026-12-24: passed in 736s (12m16s, teardown deleted), two runner pods on
distinct worker nodes with distinct engine IDs, peak live markers 2 and peak
concurrent workspace containers 2 across the two engines, each of four runs
created once and completed (two runs per engine), zero containers remaining on
either engine, both proxies returning 403 for `GET /networks`, the engine A
injected orphan destroyed at age 213.582s (`scanned: 1`,
`orphans_destroyed: 1`) with its foreign-machine-id container surviving, and
the engine B injected orphan and foreign-machine-id container both surviving
the same primary-reconciler sweep before harness cleanup.

What this rehearsal does and does not establish:

- **Observed:** two Helm-managed runner pods on two distinct kind nodes,
  one shared filtered Docker socket proxy in front of one engine (default
  mode), a TLS-only mutually-authenticated engine with chart `docker.tls`
  certificate delivery and endpoint verification (TLS mode), an active proxy
  filter in socket-proxy mode (a denied `GET /networks` returns HTTP 403), one
  `runs` queue, the org capacity cap holding across both replicas, at-most-once
  workspace provisioning, workspace network isolation and cleanup, the
  capacity-retry path recovering all runs to `complete`, the deployed
  `saq-system` orphan reconciler destroying a controlled orphan while leaving a
  foreign-machine-id workspace untouched, and the reconciler reclaiming a real
  workspace abandoned by force-deleting the runner pod mid-run after its
  configured grace age while a foreign-machine-id workspace survives.
  Distinct-engines mode additionally exercises two Helm releases sharing
  Postgres, Redis, one `runs` queue and one machine identity with two runner
  pods on distinct nodes, each resolving the same supported endpoint name to a
  distinct Docker engine (verified by distinct engine IDs from each runner's
  probe), the shared org cap reached and never exceeded across the two engines,
  at-most-once workspace creation split across both engines, cleanup on both
  engines, the filtered proxy active on both endpoints, the primary reconciler
  destroying an orphan on its own engine while leaving a foreign-machine-id
  container alive, and the primary reconciler not deleting the expired
  shared-machine-id container on the second engine.
- **Not observed:** a live result for runner pods on **separate physical
  machines**: the   `separate-hosts` harness exists and is unit-tested, including
  fail-closed refusal of loopback, mapped-loopback and same-host endpoints and
  clean-checkout matching revision/tree requirements, but it has not been run
  against two hosts because this workstation and the hosted CI runner both
  expose a single Docker daemon (the dedicated workflow also needs two
  provisioned Linux hosts and the `SEPARATE_HOSTS_SSH_KEY` and
  `SEPARATE_HOSTS_KNOWN_HOSTS` secrets).
  All observed live rehearsals above run on one host, where every kind node and
  both DinD engines are containers on that host's Docker daemon;
  distinct Docker engines **inside one Helm release** (one release exposes one
  `FARNA_CONTROL_DOCKER_HOST`; the observed distinct-engine shape is two
  releases, the second using `saqRunnerOnly=true`); a capacity-denial reset in
  distinct-engines mode (each runner runs at concurrency 1 so the shared cap of
  two is reached exactly; the denial/reset path is proved in the single-engine
  socket-proxy and TLS modes); orphan reclamation on the second engine (the
  single `saq-system` reconciler is scoped to engine A, so the second engine
  needs its own reconciler deployment to reclaim its orphans); and the
  crash-induced orphan proof in distinct-engines mode (proved in socket-proxy
  mode).

## Uninstall

```bash
helm uninstall farna-control
kubectl delete namespace farna-control  # If namespace.create=true
```

## Architecture

### Services

| Service | Description | Port |
|---------|-------------|------|
| `backend` | FastAPI API server | 8000 |
| `saq-runner` | Pipeline job executor | N/A |
| `saq-system` | Scheduler + system crons | 8081 |
| `frontend` | Vue SPA (nginx) | 80 |
| `redis` | Queue backend (embedded only) | 6379 |

### Security

- **Pod Security Admission:** `restricted` enforcement at namespace level
- **Security Context:** `runAsNonRoot`, `allowPrivilegeEscalation: false`, `capabilities.drop: ALL`
- **seccompProfile:** `RuntimeDefault` on all pods
- **readOnlyRootFilesystem:** Enabled on all containers. Frontend nginx uses `command: ["nginx", "-g", "daemon off;"]` to skip the docker-entrypoint (which writes into `/etc/nginx/conf.d/`); the nginx config is provided via a ConfigMap mount. Backend/SAQ runners use writable `/tmp` emptyDir mounts.
- **Service-account token:** `automountServiceAccountToken: false` on every pod by default; opt in per the *Kubernetes Runtime Provider* section above when the Kubernetes runtime provider is enabled.

### Resource Management

- **ResourceQuota:** Namespace-level limits for CPU, memory, and pod count
- **LimitRange:** Default container resource requests and limits
- **HPA:** Optional autoscaling for backend and frontend

## Validation Status

- [x] `helm lint` passes with default values
- [x] `helm lint` passes with EKS example values
- [x] `helm template` renders without errors
- [x] **Live EKS validation (FAR-1052, 2026-09-23):** deployed end-to-end on a
  real EKS cluster (`farna-control-validation`, EKS 1.34, 2× `m7i-flex.large` managed
  nodes, in-cluster embedded Redis, Postgres external in a sibling namespace,
  images `365370368472.dkr.ecr.us-east-1.amazonaws.com/modulo/{backend,frontend}:dev-20260923`).
  All workloads became Ready with backend/worker pods spread across **both**
  nodes (no co-location); backend `/healthz/ready` returned 200 with
  `dispatcher_reconcile` and the full gate list green — proving the FAR-1158
  readiness split (liveness `/healthz`, readiness `/healthz/ready`) holds on
  a Kubernetes cluster with more than one node. Two gaps found and fixed during this run: SAQ system
  auth was documented as optional (it is fail-closed required — see Required
  Values), and `FARNA_CONTROL_SYSTEM_DATABASE_URL` was not wired by the chart
  (without it `dispatcher_reconcile` never runs and readiness passes only during the post-start warm-up grace, then becomes 503).
- [x] **Live EKS re-validation (FAR-2770, 2026-11-26): PASSED.** A fresh install
  migrated its database, became Ready, served `/healthz/ready`, signed in through
  the UI, created a model backend and ran a pipeline to completion, then survived
  `helm upgrade` and `helm rollback`. This supersedes the blocked 2026-11-25
  attempt: that attempt failed only on the fresh-database migration defect, which
  FAR-2777 fixed (PR #3527) by replacing the retired
  `alembic upgrade 0001_v2_identity_org` bootstrap with a single
  `alembic upgrade heads`.

  Cluster identity: `arn:aws:eks:us-east-1:365370368472:cluster/farna-control-validation`
  (AWS account 365370368472), created 2026-11-26 with eksctl in `us-east-1`,
  EKS 1.34 (Kubernetes `v1.34.12-eks-9adbfea`), 2 x `m7i-flex.large` ON_DEMAND
  managed nodes (2 vCPU / 8 GiB each), chart `farna-control-0.3.330`, embedded
  Redis (`redis.embedded=true` with `redis.password`), Postgres `postgres:16` in
  the sibling namespace `farna-control-db` whose admin role (the chart's default
  superuser) holds CREATEROLE + CREATEDB so `bootstrap_role` can create the app
  and system roles,
  ingress disabled. Images were built from the current tree for `linux/amd64` and
  pushed to ECR in AWS account 365370368472 with tag `helm-validate-20261126`:

  | Image | Tag | Digest |
  |---|---|---|
  | backend | `helm-validate-20261126` | `sha256:cf7da1e43e5d08d9aef45ed0f380aec995d1c94116d02ca47b8085c7e7f1e74a` |
  | frontend | `helm-validate-20261126` | `sha256:441b4990e3ae64d3bbda5c35056e1b0eda66205c263fe8e53f6e1ff18bce0698` |

  Commands:

  ```bash
  helm lint deploy/helm/farna-control -f values-validation.yaml
  helm install farna-control deploy/helm/farna-control \
    -f values-validation.yaml -n farna-control --create-namespace \
    --wait --timeout 15m
  kubectl -n farna-control get pods -o wide
  kubectl -n farna-control logs deployment/farna-control-backend
  ```

  What was observed on 2026-11-26:

  - **Fresh-database migration.** The backend container ran one
    `alembic upgrade heads` and migrated an empty database from
    `0350_baseline_schema` to `0368_invitations_quarantine_rls`, with no revision
    literal and no psql widening step, then logged
    `Migrations complete. Starting uvicorn...`.
  - **All five workloads Ready.** `backend`, `frontend`, `redis`, `saq-runner`
    and `saq-system` each reached `1/1 Running`. The backend, frontend and redis
    pods ran on one node and the two SAQ workers on the other, so the stack is
    not co-located on a single node.
  - **Readiness.** `GET /healthz/ready` returned HTTP 200 with top-level
    `"status":"ok"` and the readiness gates green (`database`, `redis`,
    `checkpointer`, `migrations`, `saq_workers`, `system_crons`,
    `dispatcher_reconcile`, `stale_run_recovery`, `slot_reconciliation`,
    `runner_*`, `decision_record_reconcile`). The advisory `break_glass` check
    reported `degraded` because the optional `FARNA_CONTROL_BREAK_GLASS_*`
    secrets and URL were not set on this validation cluster; that is reported
    separately and does not change the top-level status.
  - **Sign-in through the UI.** A headless Chromium loaded the SPA at `/login`,
    signed in with the seeded admin, and landed on the dashboard with zero console
    errors and zero failed requests.
  - **Model backend and `FERNET_KEY`.** Creating a model backend (built-in stub
    provider, no model spend) stores the credential encrypted; the read-back
    decrypts it, and the run below proves the hub could decrypt it to build the
    adapter.
  - **Pipeline run to completion.** A one-node pipeline ran to terminal status
    `complete` (run id `2384d050-194b-4599-bbf5-0cf235542b29`), producing a run
    record the API and the UI both serve.
  - **Upgrade and rollback.** `helm upgrade` with a changed value moved the release
    to revision 2; the backend pod rolled and became Ready. `helm rollback` returned
    it to revision 1 (recorded as revision 3, "Rollback to 1"). After the rollback
    `/healthz/ready` was 200 `ok` again, a fresh sign-in succeeded, the pipeline
    list returned the pipeline, and the Pipelines page in the UI listed it.

  Observed on this fresh install and owned separately (FAR-2803, fixed later):
  the boot seed logged
  `[boot] seed environment_profiles: FAILED (ProgrammingError(... new row violates row-level security policy for table "environment_profiles"))`
  and left `environment_profiles` **empty** (0 rows); the 2026-11-26 run
  reproduced this on two boots. It did not block readiness or the pipeline run
  above (a plain agent node needs no environment profile). Current behaviour
  (FAR-2803 + FAR-3490): the boot seed creates a runner profile only for a
  provider the hub actually registers — **Bundled Runner (Docker)** when a
  Docker endpoint is set and passes TLS, **Kubernetes Runner** when the
  Kubernetes runtime provider is enabled and its SDK is available — and seeds
  none on a fresh default install; see
  [First Run: Configure an Execution Engine](#first-run-configure-an-execution-engine).

  Superseded attempt (2026-11-25, FAR-2770; PR #3525): the chart installed and four
  of the five workloads ran, but the backend crash-looped on
  `ERROR [alembic.util.messaging] Can't locate revision identified by '0001_v2_identity_org'`
  because `backend/entrypoint.sh` still booted that retired revision, so no backend
  pod became Ready and readiness, sign-in, model backends, runs, upgrade and
  rollback were unproven. Fixed by FAR-2777; re-validated by the 2026-11-26 run
  above.
- [x] **Kubernetes pre-upgrade snapshot wiring (FAR-2675):** the migration Job
  runs the shared snapshot helper as the database owner before Alembic, with a
  separate retained PVC, disk guard and bounded retention. The Job skips
  snapshotting on an ahead database, a pristine database or when no migration is
  pending; the workloads never snapshot. The chart README documents the
  controller-managed restore order and the limits of an in-cluster recovery
  point.
- [x] **Kubernetes restore rehearsal (kind, 2026-12-22):** `scripts/helm-snapshot-rehearsal.sh`
  on a kind cluster with a real Postgres 16 fixture and the backend image:
  the migration Job log showed `Pre-upgrade snapshot verified:
  <snapshot-path>` before `=== Migration Job: alembic upgrade heads ===`; the
  snapshot manifest recorded
  the pre-migration schema `0388_detection_only_outputs`; the upgrade reached
  `0389_policy_decisions`; and a one-off `farna-control restore` pod returned
  the schema to `0388_detection_only_outputs` and preserved the seeded
  pre-upgrade marker row. The
  rehearsal runs in the `helm-lifecycle` workflow after the chart lifecycle
  test; the disk guard is covered by the unit tests because kind's local-path
  StorageClass does not enforce PVC capacity.
- [ ] **Kubernetes restore limits:** full application rollback with an external
  managed Postgres and every supported CSI/StorageClass remains unvalidated.
- [x] **Chart lifecycle in kind (FAR-3132, FAR-3338):** `scripts/helm-lifecycle-test.sh`
  installs, upgrades, rolls back and drains a 2-node kind cluster. Observed
  FAR-3338 run (2026-12-20): fresh install 19 s (pre-install migration Job
  completed before the backend pod was created), upgrade 11 s (pre-upgrade Job
  completed before the replacement pod), rollback 3 s (image returned `:v1`,
  workloads Ready), node drain 9 s (no one-replica PDB blocked it), and the
  two-pod upgrade 26 s, peaking at the `maxSurge 1` bound of three
  non-terminating pods for each of backend and saq-system (a raw `kubectl get
  pod` count can also show a terminating pod during the roll); the request loop
  made 963 requests with 0 errors and 0 5xx, ending with 2
  ready backend + 2 ready saq-system pods, one migration Job, both PDBs
  permitting a drain, and the evidence key unchanged. That two-pod leg
  exercises two `saq-system` pods with **stub images** — it proves the chart
  and rollout mechanics, not SAQ cron concurrency, which is exercised against
  real Redis and two real SAQ workers in
  `backend/tests/integration/saq/test_two_system_workers.py`. The Job uses stub
  images/command in this test (hermetic); the real `alembic upgrade heads`
  runner + timeouts are asserted by `helm template` in the same script. The
  test overlay sets `migration.hookDeletePolicy` to `before-hook-creation` only
  so the completed Job survives for these ordering assertions (the production
  default additionally deletes it on success and on failure). Note this moves
  migration OFF the backend boot entrypoint onto the Job, so the "backend
  container ran the migration" description in the 2026-11-26 run below is now
  historical.
- [x] **Two-pod runner rehearsal in kind (FAR-3545, FAR-3556, 2026-12-22):**
  observed a green run of `deploy/kind/verify_helm_runner_replicas.py` on dev-1
  on a three-node kind cluster (control-plane plus two workers) with two
  `saq-runner` pods Running and Ready on two distinct `nodeName` values via the
  chart's pod anti-affinity, real backend/frontend images built from the
  checkout, real Postgres and Redis, and a test-only privileged
  Docker-in-Docker engine behind the digest-pinned filtered
  `docker-socket-proxy` (engine on a Unix socket only; proxy runs the compose
  allowlist for containers/exec/images/ping/version/info plus `EVENTS=1` for
  the rehearsal's container-create observer, with no other widening, and denies
  archive/change/export/logs/top; a denied `GET /networks` through the proxy
  returned HTTP 403; workloads use `tcp://docker-socket-proxy:2375` with no
  insecure-endpoint allowance). Both runner worker identities
  registered and consumed jobs; peak live dispatch markers was 2 and peak
  concurrent workspace containers was 2 (the org cap); each of the four runs
  had one workspace container create and one completed attempt and reached
  `complete`; one attempt was durably recorded as `capacity.org` reset and
  parked rows were reclaimed; every workspace attached only to the dedicated
  workspace bridge and every container create carried machine-id label
  `helm-replica-proof`; no dispatch marker and no workspace container remained
  after completion. An orphan container injected from a runner pod with that
  shared machine-id label and an expired creation marker was destroyed by the
  deployed `saq-system` reconciler (Redis reconciler stats recorded
  `scanned: 1`, `orphans_destroyed: 1`); a foreign-machine-id container
  survived, and zero injected containers remained after cleanup. The chart
  default stays `saqRunner.replicaCount: 1` (see "Running multiple
  `saq-runner` replicas"). Not covered by that 2026-12-22 run: pods on
  separate physical machines, a TLS remote engine inside this kind topology (the
  filtered socket proxy path is observed; the TLS gate is covered by unit
  tests), and a
  crash-induced workspace leak (the orphan is injected). TLS endpoint proof and
  crash-induced orphan proof were added by the FAR-3559 runs below.
- [x] **FAR-3559 proof extensions in kind (2026-12-23):** green local runs on
  dev-1 of both `verify_helm_runner_replicas.py --mode tls` and default
  `--mode socket-proxy`. TLS mode ran a 3-node kind cluster with two
  `saq-runner` pods on distinct worker nodes against a TLS-only Docker engine on
  port 2376 (generated proof CA, server cert and client cert; no socket proxy
  and no plaintext TCP listener), chart-installed with `docker.tls.enabled=true`
  and `docker.tls.existingSecret=docker-tls-client`; all three Docker workloads
  carried `DOCKER_TLS_VERIFY=1`, `DOCKER_CERT_PATH=/etc/docker/certs`, the
  read-only Secret mount and no insecure-endpoint allowance. Verified TLS
  `/version` returned HTTP 200 (Docker 28.5.2); missing client certificate,
  untrusted CA and cleartext HTTP were rejected. Capacity cap (peak markers 2,
  peak concurrent workspaces 2), one `capacity.org` reset, one workspace create
  per run, all four runs `complete`, dedicated bridge and shared machine-id
  labels all held over TLS; the injected orphan was destroyed by the deployed
  reconciler (`scanned: 1`, `orphans_destroyed: 1`) and the foreign machine-id
  container survived with zero containers left after cleanup. The socket-proxy
  run additionally created a real in-flight workspace, force-deleted the runner
  pod hosting it mid-run, confirmed the workspace was abandoned with the shared
  machine-id label, then observed the deployed `saq-system` reconciler destroy
  it at age 513.831s (configured 300s grace, five-minute cron tick;
  `scanned: 1`, `orphans_destroyed: 1`) while a foreign machine-id container
  survived and cleanup left zero proof containers. The harness terminalized the
  crashed run and revoked its per-run API key after observing the abandoned
  workspace, so the separate run-seal sweep could not race the orphan
  reconciler. Still NOT observed: runner pods on separate physical machines
  or distinct Docker engines behind one deployment. Blocker recorded: the proof
  environment (dev-1 and GitHub-hosted CI) is one host, kind node containers
  share its Docker daemon, and the chart intentionally exposes one
  `FARNA_CONTROL_DOCKER_HOST` for all replicas with capacity and the orphan
  sweep scoped to one engine.
- [x] **Distinct Docker engines rehearsal in kind (FAR-3571, 2026-12-24):** green
  local run on dev-1 of
  `python3 deploy/kind/verify_helm_runner_replicas.py --mode distinct-engines
  --evidence-dir /tmp/helm-runner-distinct-engines-evidence2
  --cluster-name helm-runner-distinct-engines-proof2` (exit 0, 736.078s,
  teardown deleted). A three-node kind cluster ran two privileged
  Docker-in-Docker engines in separate namespaces, each behind its own
  filtered `docker-socket-proxy`; the primary `farna-control` release (backend,
  frontend, saq-system and one runner) and a `saqRunnerOnly` runner-only
  `farna-control-runner-b` release (one runner, no other workload) shared one
  Postgres, one Redis and one `runs` queue with `FARNA_CONTROL_RUNNER_MACHINE_ID`
  `helm-replica-proof`. The two runner pods ran on distinct worker nodes
  (`...-worker` and `...-worker2`), both configured
  `FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375`, and each runner's
  engine probe returned a distinct engine ID matching its namespace's DinD
  engine (`069d573a-4216-4b58-b2ea-88d56e611559` and
  `72d99d2b-51d3-4454-b8f0-76f1b526dd82`, Docker 28.5.2). Both proxies denied
  `GET /networks` with HTTP 403. With the org cap at 2, peak live dispatch
  markers was 2 and peak concurrent workspace containers was 2 across the two
  engines; all four runs completed with exactly one workspace create each (two
  on engine A, two on engine B), dedicated workspace bridge only, expected
  machine-id label on both engines, and zero workspace containers left on each
  engine. An expired orphan injected on engine A was destroyed by the primary
  `saq-system` reconciler after 213.582s (`scanned: 1`,
  `orphans_destroyed: 1`) while a foreign-machine-id container survived; an
  expired shared-machine-id container and a foreign-machine-id container
  injected on engine B both survived the same sweep (the single reconciler is
  scoped to engine A) and were cleaned by the harness. `saqRunner.replicaCount`
  default remains 1. Still NOT proven: separate physical machines (both nodes
  and both engines are containers on the single dev-1 host), distinct engines
  inside one release (one endpoint per release; distinct engines require the
  runner-only second release), a capacity-denial reset in distinct-engines mode
  (each runner ran at concurrency 1 so the cap was reached exactly), orphan
  reclamation on a second engine without a reconciler deployed there, and the
  crash-induced orphan proof in distinct-engines mode.
- [ ] Live kind validation (FAR-1053)

## Follow-ups

- **FAR-1053:** Live kind validation (EKS done — see Validation Status)
- **Fresh-install migration blocker (found 2026-11-25, FAR-2770; FIXED 2026-11-26):**
  `backend/entrypoint.sh` no longer runs `alembic upgrade 0001_v2_identity_org`.
  FAR-2777 (PR #3527) replaced it with a single `alembic upgrade heads`, and the
  2026-11-26 validation above migrated a fresh database on the chart's own backend
  image. The old behaviour crash-looped every fresh install that boots the API-only
  backend image through `backend/entrypoint.sh` (the Helm chart and the root
  development `docker-compose.yml`); the production Docker Compose install was
  unaffected.
- **FAR-2803 (fixed):** the 2026-11-26 fresh-install run observed the boot seed
  fail for `environment_profiles` with an RLS rejection and leave the table
  empty. Current behaviour (FAR-2803 + FAR-3490): the boot seed creates a runner
  profile only for a registered provider — **Bundled Runner (Docker)** when a
  Docker endpoint is set and passes TLS, **Kubernetes Runner** when Kubernetes
  is enabled with the `kubernetes-asyncio` SDK — and seeds none on a default
  fresh install; see
  [First Run: Configure an Execution Engine](#first-run-configure-an-execution-engine).
- **Kubernetes restore rehearsal:** the chart lifecycle test proves Helm PVC
  persistence and Job wiring with a stub migration; the dedicated kind snapshot
  rehearsal proves a real Postgres dump is written before a migration and can be
  restored by a controller-managed one-off pod. It does not cover managed
  Postgres, every CSI driver, or a full production application rollback.
- **FAR-2675:** delivered; use the `migration.snapshot.*` values and the recovery
  procedure above. Keep off-cluster backups because the snapshot PVC is still
  cluster-local.
- CI `helm lint` job (requires `workflow`-scoped token)
- Redis persistence (PVC) for embedded mode
