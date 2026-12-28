# DigitalOcean on Farna Control

<!-- FAR-3636: DigitalOcean as an agent runtime provider. The simplest
     conforming integration uses the existing runtime providers - DOKS through
     the `kubernetes` provider and a Droplet as a remote Docker host through
     `runner_docker` (T2b) - with no new provider type or adapter. -->

> **Validation status: live DigitalOcean validation NOT executed as of
> 2026-12-27.** No DigitalOcean credentials are present in this workspace (vault
> entry names, root `.env` key names and repository secret names were checked
> without printing values). Live validation FAR-3637 was parked and moved to
> Canceled because DigitalOcean would not accept payment details and the account
> could not be activated. DOKS is NOT in the managed Kubernetes conformance
> rotation, so no DOKS conformance claim exists. Treat every command below as
> expected-correct but unverified live. Record the validation date and results
> here when the run happens.

## 1. Assessment summary

Farna Control's provider vocabulary is fixed at `local_docker`, `e2b`, `local`,
`runner_docker` and `kubernetes`. DigitalOcean needs **no new provider type and
no adapter** for either supported path.

| Path | Existing provider | Fit | Adapter needed |
| --- | --- | --- | --- |
| DigitalOcean Kubernetes (DOKS) | `kubernetes` (T3) | Fit | None |
| DigitalOcean Droplet as a remote Docker host | `runner_docker` (T2b) | Fit | None |
| Harness Runtime and `/v2/sandboxes` | none | Not now (public preview, RIC1 only; missing enumeration metadata; no live credentials) | No adapter built |
| MicroVMs (`/v2/microvms`) | none | Not a fit | No |
| DigitalOcean Functions | none | Not a fit | No |
| App Platform | none | Not a fit | No |

### DigitalOcean managed sandbox and serverless offerings (not integrated)

- **Harness Runtime and the `/v2/sandboxes` API (December 2026)** are a public
  preview available only in RIC1. They are hardware-isolated microVM sandboxes
  with create, list, get, update `max_timeout_seconds` (60-86400), pause,
  resume, fork and delete; SSE streaming exec (`/v2/sandboxes/{id}/exec`); file
  upload, download, info, list and remove; create-time egress `allow_hosts` /
  `allow_ips` and VPC selection; templates, snapshots and workspaces; sizes from
  `mars-1vcpu-1gb` to `mars-16vcpu-32gb`; up to 100 sessions per team; and
  per-second CPU ($0.044/vCPU-hour), memory ($0.0095/GB-hour), storage and
  egress pricing. Persistent workspaces are a public preview with per-team
  opt-in. The sandbox list response exposes only `sandbox_id`, `template`,
  `state`, `size_slug`, `created_at`, `expires_at`, `max_timeout_seconds`,
  `workspace_id`, `ingress_ports`, `restored_from_snapshot_id` and `agent`.
  There is no
  name, tag or deployment-identity field, so the identity- and org-scoped orphan
  enumeration required by ADR 040 and ADR 051 is not directly available without
  a new design. No DigitalOcean account or credential exists in this workspace,
  so a live conformance run cannot be validated here. ADR 051 forbids
  speculative provider builds and makes a second managed-sandbox (T2a) provider
  demand-triggered. Revisit an adapter only when the API is generally
  available, identity-scoped enumeration exists, per-provider cost-rate handling
  exists, and there is operator demand and a credential to validate against.
- **DigitalOcean MicroVMs (`/v2/microvms`)** are isolated-kernel microVMs
  available only in MKC1. Commands time out after 40 seconds, combined
  stdout/stderr is capped at 4 MiB and truncated, no streaming exec is listed
  for commands, file transfer is capped at 64 MiB, and Docker-in-Docker is not
  supported. They cannot satisfy long-running `sandbox_agent` commands or
  streaming output.
- **DigitalOcean Functions** cap execution at 15 minutes with 128 MB-1 GB
  memory and no persistent storage or volumes. They have no arbitrary workspace
  lifecycle or exec stream.
- **App Platform** builds and deploys applications from git or containers. It
  has no arbitrary workspace lifecycle or exec contract.

### Alternatives and when to choose each

| Option | Tier | Bounded egress allowlist | Billing shape | When it wins |
| --- | --- | --- | --- | --- |
| E2B | T2a managed sandbox (already integrated) | Yes - node-level `egress_policy: selected` + `egress_allowlist` | Metered per second of use | A managed sandbox is wanted today, or a bounded egress allowlist is required now |
| Kubernetes on DOKS | T3 | Yes - your NetworkPolicy, RBAC and admission policy | DOKS node-pool rate | You want operator-controlled RBAC, admission and bounded egress on DigitalOcean |
| Docker on a Droplet (or Hetzner VM) | T2b | No - only `network_policy: none` | Flat VM rate | Steady heavy workloads where a flat VM is cheaper than metered sessions |

Recommendation for DigitalOcean today: DOKS through `kubernetes` for operator
controls and bounded egress; a Droplet through `runner_docker` for flat-rate
steady workloads; keep E2B for a managed sandbox today; defer a DigitalOcean
T2a adapter.

## 2. DOKS operator runbook (Kubernetes provider)

### Prerequisites

- DOKS on Kubernetes 1.25 or newer (current DOKS versions are 1.31-1.37) so Pod
  Security Admission is available. DOKS uses Cilium as its CNI, which supports
  NetworkPolicy, and Cilium enforces the optional workspace NetworkPolicy.
- `kubectl`, Helm 3.10 or newer, and `doctl`.
- PostgreSQL 16 and Redis 7 or newer reachable from the cluster (the Helm chart
  deploys no database).
- Image pull credentials for the GHCR images (the chart accepts
  `imagePullSecrets`).

### Step 1 - create the cluster and fetch kubeconfig

Create the cluster in the Control Panel or with `doctl`, then fetch its
kubeconfig. List the supported versions with
`doctl kubernetes options versions` and substitute a pinned version slug if
preferred.

```bash
doctl kubernetes cluster create farna-doks \
  --region lon1 \
  --version latest \
  --node-pool "name=workers;size=s-4vcpu-8gb;count=2"
doctl kubernetes cluster kubeconfig save farna-doks
```

On modern Kubernetes and `doctl`, the saved kubeconfig uses a revocable OAuth
token. The legacy path yields a 7-day auto-renewing certificate instead; if you
use it, plan for rotation. If Farna Control reaches the API server from outside
the cluster, restrict the DOKS control-plane firewall to Farna Control's egress
IP address.

### Step 2 - install Farna Control on the cluster (recommended)

Install the Helm chart in the DOKS cluster with the Kubernetes runtime provider
enabled. Example values:

```yaml
namespace:
  name: farna-control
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

To run workspace pods under a dedicated ServiceAccount, add
`FARNA_CONTROL_KUBERNETES_SERVICE_ACCOUNT` to the `backend`, `saqRunner` and
`saqSystem` env maps (default is `default`). The chart sets `restricted` Pod
Security Admission labels on the namespace. Grant the chart ServiceAccount a
namespaced Role and RoleBinding in the workspace namespace with pods
create/get/list/delete, `pods/exec` create and `pods/log` get - never a
ClusterRole; the full least-privilege Role/RoleBinding and workspace
ServiceAccount setup are in the Kubernetes guide at
https://farna.dev/control/docs/kubernetes.

### Step 2 (alternative) - Farna Control outside DOKS

If Farna Control runs outside the cluster, mount a kubeconfig file and point
the standard kubeconfig chain at it via `KUBECONFIG`. Set the same
`FARNA_CONTROL_KUBERNETES_ENABLED`, `FARNA_CONTROL_KUBERNETES_NAMESPACE` and
optional `FARNA_CONTROL_KUBERNETES_SERVICE_ACCOUNT` variables. The DOKS
control-plane firewall must allow the API server from Farna Control's egress IP.
The provider uses in-cluster authentication automatically when
`KUBERNETES_SERVICE_HOST` is set and otherwise uses `KUBECONFIG` (or the default
kubeconfig path), so a mounted kubeconfig never overrides in-cluster auth. Plan
for token rotation or revocation when using an OAuth-token kubeconfig.

### Step 3 - create and verify an environment profile

Create an environment profile with the API (or the UI):

```json
{
  "name": "DOKS workspace",
  "provider_type": "kubernetes",
  "image_ref": "python:3.13-slim",
  "capabilities": [],
  "config_json": {"memory_mb": 2048},
  "network_policy": "outbound",
  "persistence_policy": "ephemeral"
}
```

```bash
curl -X POST "$FARNA_CONTROL_URL/api/v1/environment-profiles" \
  -H "Authorization: Bearer $FARNA_CONTROL_API_KEY" \
  -H "Content-Type: application/json" \
  -d @profile.json
```

Run the profile test (`POST /api/v1/environment-profiles/<id>/test`), which
streams provision, echo and destroy events, or trigger a `sandbox_agent` run
bound to the profile. Watch workspace pods in the namespace (workspace pods
carry the current provider label):

```bash
kubectl get pods -n farna-control -l farna-control.provider=kubernetes -w
```

### Bounded egress on DOKS

Keep the profile's `network_policy` at `outbound` for the permissive default.
For bounded egress, enable the chart's workspace NetworkPolicy
(`workspaceNetworkPolicy.enabled=true`). The chart renders one namespace-scoped
NetworkPolicy selecting the workspace pods with a deny-by-default egress rule
and an exact CIDR-plus-port allowlist, and injects
`FARNA_CONTROL_WORKSPACE_NETWORK_POLICY=enabled` into the control-plane
workloads. Cilium on DOKS enforces that policy. With the chart signal present a
`network_policy: none` (deny-all) profile is accepted and recorded as a
`declared` posture; without the signal it is refused. A `selected`-mode request
is always refused with `ProviderCapabilityUnsupportedError`, because a
NetworkPolicy cannot express the hostname allowlist. The chart value is off by
default, so a cluster without it keeps deny-all fail-closed.

### Workload identity caveat

DigitalOcean does not document a DOKS pod-identity federation equivalent to AWS
IRSA, GKE Workload Identity or AKS Entra workload identity; do not assume one
exists. Credentials for workspaces reach a workspace through environment
profile or agent environment injection, or through organisation secret
references. If you attach your own identity mechanism to a workspace
ServiceAccount, verify it yourself.

### Orphan sweep on DOKS

The workspace-orphan reconciler's destroy path is gated by
`RUNNER_RECONCILER_DESTROY_ENABLED` (default off, log-only soak mode).
Kubernetes workspace pods carry the provider label, creation marker and
deployment-identity annotation the reconciler filters on. When more than one
deployment shares a cluster, set the same `FARNA_CONTROL_RUNNER_MACHINE_ID` on
the `backend`, `saqRunner` and `saqSystem` workloads so each deployment's sweep
sees only its own workspaces; when unset the identity falls back to the
machine hostname.

## 3. DigitalOcean Droplet operator runbook (remote Docker / T2b)

This is the same T2b shape as any rented Docker VM. The validated
pattern and its deferred-validation banner live in
`docs/operations/bundled-runner-rented-compute.md`; this section names the
DigitalOcean steps.

1. **Provision a dedicated Ubuntu Droplet** (2 vCPU / 4 GiB floor, more for
   concurrency) used only for the runner engine. In the DigitalOcean cloud
   firewall allow TCP 2376 only from Farna Control's egress IP address (or
   addresses). Never expose port 2375 publicly.
2. **Install Docker** on the Droplet and deploy the filtered socket proxy from
   `deploy/compose/runner.yml` in front of the engine, with the socket mounted
   read-only and no host-published ports facing the public interface. Create
   the internal `farna-runner-mediated` network (with `Internal: true`) and the
   `modulo-runner-workspace` bridge exactly as in Step 3 of
   `docs/operations/bundled-runner-rented-compute.md`. That step also explains
   how to run the egress mediator on the Droplet attached to the internal
   network with the `egress-mediator` alias, reachable by the control plane at
   the probe URL, and able to reach the configured job-facing broker origin.
   Do not expose the raw Docker socket or publish the mediator publicly for
   this shape.
3. **Configure TLS or mutual TLS** per §8 of
   `docs/security/bundled-runner-operator-guide.md`: port 2376, `ca.pem`,
   `cert.pem` and `key.pem` in the certificate directory, and the daemon started
   with `--tlsverify`. Mutual TLS is recommended for production.
4. **Point Farna Control at the Droplet** on every workload that touches Docker
   (`backend`, `saq-runner`, `saq-system`):

   ```bash
   export FARNA_CONTROL_DOCKER_HOST=tcp://<droplet-ip>:2376
   export DOCKER_TLS_VERIFY=1
   export DOCKER_CERT_PATH=/etc/farna/docker-certs
   export FARNA_CONTROL_RUNNER_MACHINE_ID=<deployment-id>
   ```

   `FARNA_CONTROL_RUNNER_MACHINE_ID` is optional; set it when more than one
   deployment shares the engine so orphan sweeps stay scoped. A non-loopback
   `tcp://` endpoint without TLS is rejected at registration with remediation;
   the `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT=1` escape hatch is not the
   path for a public-IP Droplet.
5. **Verify bridge isolation before trusting it.** Run on the Droplet:

   ```bash
   sudo iptables -S | grep DOCKER-ISOLATION
   sudo nft list ruleset 2>/dev/null | grep -i isolation
   ```

   If the `DOCKER-ISOLATION` chains are absent, add the host-firewall
   mitigation from    `docs/operations/bundled-runner-rented-compute.md` §3 (allow
   the proxy port and any mediator probe port only from the Farna Control host;
   keep the internal mediated network internal and drop traffic from runner
   subnets toward the default bridge and host-published ports).
6. **Verify the endpoint.** After restart, the boot seed creates the "Bundled
   Runner (Docker)" environment profile when the endpoint passes the TLS gate.
   Run the profile test (`POST /api/v1/environment-profiles/<id>/test`) and a
   `sandbox_agent` node, confirming live output streams and the workspace
   container is destroyed at teardown.

### Droplet limitations (T2b)

- **Mediated egress requires the Droplet-side mediator.** The default
  `required` mode needs the egress mediator on an engine the jobs can reach
  (see step 2): jobs join only the internal `farna-runner-mediated` network
  and the mediator applies the sealed `outbound` or `selected` policy. Without
  that mediator, either deploy it or explicitly select
  `FARNA_CONTROL_EGRESS_MEDIATION=unmediated`; the `network_policy: none`
  opt-out remains available, but unsupported/unmediated egress is not bounded.
- **Persistence is ephemeral.** Non-ephemeral persistence is not available for
  `runner_docker`.
- **Flat cost.** The Droplet bills its hourly or monthly rate whether idle or
  busy.
- **You own the host.** Operating system, Docker engine, TLS certificates and
  proxy image patching are the operator's responsibility.

## 4. Run-level status, errors and cost

- **Status.** The Kubernetes provider returns the pod phase (`running`,
  `pending`, and so on), returns `terminated` when the pod is gone, and returns
  `unknown` when the Kubernetes API query fails. The Docker provider returns the
  container state, returns `terminated` for an untracked or gone container, and
  returns `unknown` when the query fails.
- **Errors.** There is no silent provider fallback. The provider hub raises
  `ProviderNotConfiguredError` naming the missing environment variable for a
  known provider that is not configured, and `UnknownProviderTypeError` for a
  type outside the provider vocabulary. On DOKS, unreachable API, configuration
  load or exec-stream failures raise `BackendUnreachableError`; a pod that does
  not reach Running in time raises `ProvisionTimeoutError`; a missing pod exec
  reference raises `UnknownRefError`; a refused egress or isolation request
  raises `ProviderCapabilityUnsupportedError` and is terminal. A remote Docker
  endpoint without TLS is refused at registration with remediation and never
  registers silently.
- **Cost.** Non-E2B sandbox wall-clock cost is currently estimated at the E2B
  rate (`E2B_SANDBOX_USD_PER_HOUR`) in the cost controller - the open ADR 040
  recorded defect. ADR 051 states that a second provider must not inherit the
  E2B rate and that the per-provider rate mechanism is an open point. DOKS and
  Droplet run cost estimates therefore use the E2B rate and are **not** a
  DigitalOcean invoice. DigitalOcean bills DOKS node pools and the Droplet flat
  VM rate directly.

## 5. Human-gated follow-up

**FAR-3637** is parked and moved to Canceled because DigitalOcean would not
accept payment details and the account could not be activated, so live
DigitalOcean validation cannot run here. DOKS is not in the managed Kubernetes
conformance rotation, so no `K8S_CONFORMANCE_DOKS_KUBECONFIG` repository secret
is required or stored. The DOKS and Droplet runbooks above remain
expected-correct but unverified live. If a working DigitalOcean account is
restored, re-open validation (provision a DOKS cluster, store its raw kubeconfig
under the `K8S_CONFORMANCE_DOKS_KUBECONFIG` repository secret, re-add the DOKS
conformance arm to the managed rotation, execute the Droplet walkthrough) and
record the outcomes in the validation banner and the managed conformance notes.
