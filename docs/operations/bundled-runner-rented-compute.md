# Bundled Runner on rented compute (T2b)

<!-- FAR-1049 (T2b of the Agent Execution Tiers plan, ADR 029). Audience:
     operators who want the Bundled Runner to execute on a rented VM
     (Hetzner, Ubicloud, any Docker host) while Farna Control itself runs
     elsewhere. Companion: docs/security/bundled-runner-operator-guide.md
     (§5 network shape, §7 verifying the install, §8 remote engine –
     TLS/mTLS, escape hatch, loopback exemptions); docs/security/
     bundled-runner-trust-boundary.md (threat model, egress position). -->

> **⚠️ Validation status: walkthrough NOT executed end-to-end (FAR-1049, T2b).**
> This document is written from the Bundled Runner's **documented** requirements
> (operator guide §5, §7, §8; the trust-boundary doc; the FAR-1038 TLS gate).
> The live validation – provisioning a real VM at a provider and recording an
> actual end-to-end run – is **DEFERRED**: it needs a provider account and a
> VM, which the writing host does not have. **No step below has been executed
> against a real rented engine as part of writing this document.** Treat every
> command as expected-correct but unverified. When the validation run happens,
> record its date and results in this banner.

## 1. What T2b is (and is not)

Hetzner, Ubicloud, or any Docker host is **not a new execution tier**. It is
**T1 – the Bundled Runner – on rented compute**. It already works today:
point `FARNA_CONTROL_DOCKER_HOST` at the VM (with TLS, per FAR-1038, see operator
guide §8) and the Bundled Runner runs there, including from a Farna Control
deployment running elsewhere. The deliverable for this shape is
documentation and validation, **not an adapter**.

### T2b vs T2a

| | **T2a – managed sandbox (E2B)** | **T2b – Bundled Runner on rented compute (this doc)** |
|---|---|---|
| Where the workspace runs | The vendor's managed sandbox fleet | A Docker engine on a VM **you** rent and administer |
| Setup | Zero infra – bind a profile and go | Provision VM, install Docker, deploy the socket proxy, configure TLS |
| Billing shape | Metered per second of actual sandbox use; ~zero when idle | Flat VM rate (hourly/monthly), the same whether idle or busy |
| Egress allowlist | **Yes** – node-level `egress_policy: selected` + `egress_allowlist`, enforced fail-closed inside the sandbox | **No** – same accepted gap as T1 (see §5) |
| Patching / ops | The vendor's problem | Your problem (kernel, Docker, TLS certs, proxy image bumps) |
| Which to choose | Bursty or light use; when you need a bounded egress allowlist **today** | Steady heavy use where a flat VM is cheaper than metered seconds; when workloads must stay on compute you control |

Both run the same `sandbox_agent` **node contract**. The container
hardening defaults (uid 1001, read-only rootfs, dropped caps,
seccomp/AppArmor – operator guide §7, trust-boundary doc "Container
hardening") are **Docker-tier-only**: the Docker/Bundled Runner tier
enforces them at container create-time, while the E2B managed sandbox's
isolation is vendor-managed. The difference is who owns the metal and who
owns the isolation (and the egress story).

## 2. Walkthrough

Runnable, honest steps. **Not yet executed end-to-end** – see the
validation-status banner above.

### Step 1 – Provision a VM at a mainstream provider

For a step-by-step DigitalOcean Droplet walkthrough of this same T2b shape
(including the cloud firewall and bridge-isolation checks), see
`docs/operations/digitalocean.md`.

Any provider works; the requirement is a Linux VM you can run Docker on and
open a firewall for, e.g.:

- **Hetzner Cloud** – CX/CPX series, any region.
- **Ubicloud** – bare-metal-ish VMs, usage-metered.
- Any other provider (DigitalOcean, Linode, AWS EC2, a local Proxmox host…).

Size floor: the Bundled Runner provisions workspaces at 1.0 CPU / 1 GiB
(plus the host's own Docker overhead). A 2 vCPU / 4 GiB VM comfortably runs
a few concurrent workspaces. Note the concurrency preflight (operator guide
§10): the Concurrency tab sizes the org's sandbox cap against the engine's
reported `/info` resources at 1.0 CPU / 1 GiB per container, worst case.

Record the VM's public IP – Farna Control will reach it over the network, so this
endpoint **requires TLS** (step 4).

### Step 2 – Install Docker on the VM

Standard upstream install on the VM (example for Debian/Ubuntu – follow the
current official instructions for your distro):

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"   # re-login for the group to take effect
docker version                     # client + server both present = OK
```

Verify the engine version you are actually running and note it – the
bridge-isolation caveat in §4 is engine-dependent, and you will verify it
there before trusting the containment claim.

### Step 3 – Deploy the socket proxy in front of the engine

Never expose the raw Docker socket over the network. Deploy the same
filtered proxy the overlay ships (`lscr.io/linuxserver/socket-proxy`,
digest-pinned in `deploy/compose/runner.yml`) on the VM, with the socket
mounted read-only and **no host-published ports** facing the public
interface – Farna Control reaches it over a private/firewalled path or through the
TLS front you add in step 4.

The overlay's proxy config is host-agnostic: copy the `docker-socket-proxy`
service definition from `deploy/compose/runner.yml` (the `CONTAINERS`,
`EXEC`, `IMAGES`, `PING`, `VERSION`, `INFO`, `POST` and deny-refinement
environment block) into a small compose file on the VM and `docker compose
up -d`. The allowlist it enforces is documented in the trust-boundary doc
(“Allowlist (endpoint → proxy config mapping)”) and is tested, not claimed.

Declare BOTH runner networks on the VM, and run the egress mediator on an
engine the jobs can reach. With the default
`FARNA_CONTROL_EGRESS_MEDIATION=required`, broker-enabled jobs join ONLY the
internal `farna-runner-mediated` network; `modulo-runner-workspace` is the
bridge used only when an operator explicitly sets
`FARNA_CONTROL_EGRESS_MEDIATION=unmediated`:

```bash
docker network create --internal farna-runner-mediated
docker network create modulo-runner-workspace
```

The compose overlay on a single-host stack starts `egress-mediator` and creates
these networks for you. For THIS remote-engine shape the overlay runs on the
other host, so the VM needs its own mediator attached to
`farna-runner-mediated` with the network alias `egress-mediator` (or an explicit
`FARNA_CONTROL_EGRESS_MEDIATOR_URL` pointing at a name jobs can resolve). Run
`python -m farna.core.egress_mediator_entrypoint` from the same release image
with the same `FERNET_KEY` as the control plane; the wrapper derives only the
general-egress token key and removes the master key before starting the
mediator. Pass no provider credential and mount no Docker socket. Make its
`/health` reachable from the control plane via
`FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL`, and make its plain-HTTP
`FARNA_CONTROL_EGRESS_BROKER_URL` origin reachable from the VM (set the global
value on the mediator and `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER` on the
control plane to a URL both can reach; the Docker loopback rewrite to
`host.docker.internal` is for local Docker, not a remote VM). The broker
exemption applies only to `POST` requests under
`/api/v1/egress/broker/<run_id>/proxy/` and to the pinned
`GET /api/v1/agent-versions/<uuid>/bundle` request; `CONNECT` to the broker
origin is refused. If you publish the mediator port for the health probe,
firewall it to the control-plane host only. Without mediation, set
`FARNA_CONTROL_EGRESS_MEDIATION=unmediated` explicitly (not a bounded-egress
configuration).
A desktop/native launcher install owned by the control plane also ensures
both networks at boot on a host-local engine and starts the host-side mediator
only when the internal network's bridge gateway is bindable on that host;
Docker Desktop and remote engines report a VM-side gateway, so the launcher
refuses and the doctor fails until a mediator container runs on the engine
(FAR-3050, FAR-3369). This deployment owns no launcher on the host, so do not
rely on that path. Docker's embedded DNS can still forward lookups from the
internal bridge to the host resolver; treat DNS as an unmediated channel. The
filtered proxy this deployment reaches by default denies `/networks/*`, so a
launcher-side ensure cannot create them through that endpoint either.

### Step 4 – TLS for the endpoint (NON-OPTIONAL for non-loopback)

**A non-loopback `tcp://` Docker endpoint requires TLS (FAR-1038).** A
remote engine endpoint without TLS is rejected at provider registration with
an actionable error, on every path (provider registration and the orphan
reconciler alike). Full configuration instructions – server TLS vs mutual
TLS (mTLS), `DOCKER_TLS_VERIFY`, `DOCKER_CERT_PATH`, the daemon's
`--tlsverify` flags – are in the operator guide **§8 “Remote engine” →
“TLS configuration”**. Summary:

- **Mutual TLS (mTLS)** is the recommended production configuration: all
  three of `ca.pem`, `cert.pem`, `key.pem` in `DOCKER_CERT_PATH`; both ends
  authenticate. The daemon typically listens on `2376` (TLS) instead of
  `2375` (plaintext).
- **Server TLS** (one-way, `ca.pem` only) verifies the engine's certificate
  but does not authenticate the client – weaker, acceptable only where
  client authentication is provided some other way.
- **Loopback endpoints are exempt** (`tcp://localhost:2375`,
  `tcp://127.0.0.1:2375`, `tcp://[::1]:2375`, unix sockets, and the
  shipped compose-internal `tcp://docker-socket-proxy:2375`) because they do
  not traverse a network. A rented VM reached from a *different* host is
  never loopback – the exemption does not apply to this walkthrough.
- The `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT=1` escape hatch exists for
  isolated private bridges and logs a prominent warning; it is **not** the
  path for a public-IP rented VM. See operator guide §8 caveats.

### Step 5 – Point `FARNA_CONTROL_DOCKER_HOST` at the VM

On the Farna Control deployment (wherever it runs – it does not need to be on the
VM), set the endpoint env vars following the documented 4-step chain
(`FARNA_CONTROL_DOCKER_HOST` → `DOCKER_HOST` → local socket):

```bash
export FARNA_CONTROL_DOCKER_HOST=tcp://<vm-public-ip>:2376   # TLS port
export DOCKER_TLS_VERIFY=1
export DOCKER_CERT_PATH=/etc/modulo/docker-certs      # ca.pem, cert.pem, key.pem
```

Set the same three variables on every process that touches Docker: the
`backend`, `saq-runner`, and `saq-system` services (the overlay sets them
on all three; a manual remote setup must too – see operator guide §2).

Additional operational env for a shared or multi-deployment engine:

- `FARNA_CONTROL_RUNNER_MACHINE_ID` – set it if more than one deployment shares
  the engine; the reconciler's machine-identity label then scopes each
  deployment's orphan sweep to its own workspaces (operator guide §6).
- The registration matrix (operator guide §2): `runner_docker` registers
  when a Docker endpoint env (`FARNA_CONTROL_DOCKER_HOST` or `DOCKER_HOST`) is set.
  An unrelated `FARNA_CONTROL_RUNNER_*` variable (such as `FARNA_CONTROL_RUNNER_MACHINE_ID`)
  does not register it (FAR-996). With no endpoint set it does not register,
  and binding a profile raises a typed dispatch error naming
  `FARNA_CONTROL_DOCKER_HOST` – never a silent fallback.

**Runner image on the engine.** The pinned runner image must exist on the
VM's engine before dispatch can provision a workspace (or the engine must be
able to pull it). The release workflow builds `runner-opencode`, resolves its
manifest digest, and bakes it into the Bundled Runner template constant, so a
release install is pinned to a pullable digest. Check the operator guide §3
for the digest you are pinned to. If the profile still carries the all-zero
placeholder (a row seeded by an older build), the Runners page reports it as
drifted; apply the template to write the released digest. To pin your own
build, use `deploy/docker/runner-opencode.Dockerfile`, set its digest on the
profile, and the image reference becomes operator-owned.

### Step 6 – Run a `sandbox_agent` node and collect its output

This is the same acceptance sequence as operator guide §7, driven over the
remote endpoint:

1. **Through-proxy sanity** from inside the backend container:
   `GET http://<proxy>:2375/_ping` → `OK`;
   `GET http://<proxy>:2375/networks` → `403` (allowlist proof).
   With TLS in front, use the TLS-enabled client equivalent
   (`docker --tlsverify -H tcp://<vm>:2376 version`).
2. Run a `sandbox_agent` node bound to the seeded **“Bundled Runner
   (Docker)”** profile (llm mode with a stub model backend, or script
   mode). Watch on the VM:
   - the workspace container appears on the internal `farna-runner-mediated`
     network (or `modulo-runner-workspace` only when mediation is explicitly
     unmediated) with the hardening config (read-only rootfs, dropped caps,
     uid 1001), and reaches public destinations only through the mediator;
   - live output streams mid-exec;
   - `output.json` is collected;
   - the container is destroyed at teardown.
3. **Failure-path check:** kill the engine (or `docker kill` the workspace)
   mid-exec – the node must fail RETRYABLE, never as a completed run with a
   fabricated zero exit.
4. The Docker-marked acceptance suite (`uv run pytest tests/docker -m
   docker -W "error::pytest.PytestUnraisableExceptionWarning"
   --disable-warnings` from `backend/`) requires a live engine; run it
   against this engine once the live validation is performed.

Record the outcome of steps 1–3 in the validation-status banner when this
walkthrough is actually executed.

## 3. Operational requirements for a remote engine

A remote engine is not “the local setup, elsewhere”. These requirements are
non-negotiable for the shape to hold:

1. **TLS/mTLS on the endpoint (FAR-1038).** Non-loopback `tcp://` without
   TLS is rejected at registration. Configure per operator guide §8;
   mTLS recommended for production. Loopback exemptions do not apply when
   Farna Control and the engine are different hosts.
2. **The socket proxy in front of the engine.** The raw socket is a
   documented operator override, never the default. The filtered proxy is
   accident-prevention for the backend's Docker client (it is *not*
   containment of a compromised backend – trust-boundary doc, “Docker
   endpoint filtering”). Keep the proxy's allowlist as shipped; widening it
   fails the docker-marked CI assertions.
3. **A dedicated host.** Run the runner engine on a VM used for this
   purpose, not on the host running unrelated production services. Rationale:
   a workspace with permitted egress on the same host as other services can
   reach host-published ports (the default compose rebinds them to
   `127.0.0.1`, FAR-1035, which blocks the loopback case – but a dedicated
   host removes the question entirely), and engine-level breakouts are
   engine-level. One deployment per engine, or set
   `FARNA_CONTROL_RUNNER_MACHINE_ID` when sharing (operator guide §6).
4. **The job network and mediator.** With mediation required (the default),
   broker-enabled workspaces attach ONLY to the internal
   `farna-runner-mediated` network at create-time via `NetworkingConfig`, and
   reach the outside only through the VM-side mediator described in step 3.
   They never join the compose/backend network and never resolve the proxy's
   DNS name (engine-guaranteed, hard-asserted). The internal network must be
   created with `Internal: true`; a same-named non-internal network is a
   misconfiguration. The `modulo-runner-workspace` bridge is used only for
   `FARNA_CONTROL_EGRESS_MEDIATION=unmediated`; declare both on the VM
   (step 3). The `workspace_network` value is validated at three layers (CRUD,
   dispatch, provider – FAR-1020, trust-boundary doc); only plain
   deployment-owned bridge names are accepted.
5. **The engine-dependent bridge-isolation caveat – VERIFY IT (see below).**

### Bridge isolation is engine-dependent – verify, then mitigate

Cross-network IP reachability between the workspace bridge and the
backend/proxy bridge relies on the **engine's own bridge-isolation rules**
(`DOCKER-ISOLATION` iptables chains). This was verified in the phase-0
spike (name-blocked *and* IP-blocked) and is re-asserted by the
docker-marked harness suite – **but the IP leg is engine-dependent.** The
harness runs a control experiment first and skips the IP assertion with an
explicit notice when an engine demonstrably permits cross-bridge traffic.

**Observed broken:** the engine no longer installs the
`DOCKER-ISOLATION` ruleset – observed 2026-09-10 on Docker Desktop engine
29.7.2. On such engines, name resolution is still blocked (the workspace
resolves no proxy DNS name), but **IP-level reachability from a workspace
to the proxy/backend bridge is not blocked by the engine.**

**Verification step (run on the target engine before trusting the
containment claim):**

```bash
# iptables backend - expect DOCKER-ISOLATION-STAGE-1/2 chains:
sudo iptables -S | grep DOCKER-ISOLATION

# nftables backend:
sudo nft list ruleset 2>/dev/null | grep -i isolation
```

- **Chains present** → the engine installs bridge isolation; the IP leg of
  the containment claim holds.
- **No `DOCKER-ISOLATION` chains** → the engine does **not** enforce
  cross-bridge isolation. Do not rely on it.

**Mitigation (required when isolation is absent):** firewall the proxy
endpoint (or the workspace subnet) **at the host**, so a workspace cannot
reach the proxy/backend bridge by IP even without the engine rules. For
example, with `ufw`/`nftables` on the VM:

- allow the proxy/backend port only from the Farna Control host's IP (not from the
  workspace bridge's subnet), and/or
- drop traffic sourced from the `modulo-runner-workspace` bridge subnet
  (e.g. `172.x.y.0/24` – check the actual subnet with
  `docker network inspect modulo-runner-workspace`) toward the default
  bridge and any host-published ports.

The same rule applies to the default compose's own network shape if you run
Farna Control and the engine on one host: verify the engine, and firewall if the
ruleset is missing. The trust-boundary doc states this caveat as the
authoritative version – keep them in sync if either changes.

## 4. Cost shape – rented VM vs managed sandbox (T2b vs T2a)

So a reader can choose between T2a and T2b knowingly:

| Cost dimension | **T2b** rented VM | **T2a** managed sandbox (E2B) |
|---|---|---|
| Billing model | **Flat** – a fixed hourly/monthly VM rate | **Metered** – per second of actual sandbox use |
| Idle cost | Full price whether or not any pipeline runs | ~zero when nothing runs |
| Busy cost | Same flat rate up to the VM's capacity; over capacity = resize (a bigger flat rate) | Scales linearly with concurrent sandbox-seconds |
| Setup cost | One-off: VM, Docker, proxy, TLS, patching cadence | Zero infra setup |
| Ops cost | Ongoing: OS/Docker updates, TLS cert renewal, proxy image bumps, engine-version monitoring (see §3, bridge-isolation caveat) | None – the vendor operates the fleet |
| When it wins | Steady, heavy, predictable usage where a flat VM is cheaper than metered seconds; data-residency requirements that pin compute to a chosen provider; bounded Docker egress when you operate the mediator on that engine (§5) | Bursty/light usage; spiky concurrency; in-sandbox E2B allowlisting without operating a VM; when you don't want to operate a VM |

Rule of thumb: at low or bursty utilization the metered T2a sandbox is
cheaper *and* lower-effort; at sustained high utilization a modest flat VM
is usually cheaper, while T2b carries the mediator, network and broader ops
surface described in §5. Bounded egress is available on both: T2b through
the mediated Docker egress path when you run the mediator on the rented
engine, T2a through the in-sandbox selected allowlist, and T3 through the
customer's cluster controls.

## 5. What a remote engine does NOT give you

**A remote engine is placement, not policy.** Moving T1 to a rented VM
changes *where* the workspace runs; it does not by itself configure egress
mediation on that engine:

- **Mediated Docker egress is available on a remote engine, but the operator
  must run the mediator on that engine.** With the default
  `FARNA_CONTROL_EGRESS_MEDIATION=required`, broker-enabled Docker workspaces
  attach only to the internal `farna-runner-mediated` network and reach public
  destinations only through the egress mediator (`python -m
  farna.core.egress_mediator_entrypoint`), which enforces the sealed `selected` allowlist
  or `outbound` policy and refuses private and metadata destinations. The
  compose overlay starts the mediator and creates `farna-egress-control` and
  `farna-runner-mediated` for a single-host stack; a rented VM running its own
  Docker engine needs the same mediator and internal network reachable from
  that engine, with the broker origin reachable from the mediator. A missing or
  unhealthy mediator fails closed with `egress.mediator_unavailable`; the
  explicit `FARNA_CONTROL_EGRESS_MEDIATION=unmediated` opt-out restores
  unmediated `modulo-runner-workspace` bridging and is not bounded egress.
  The per-profile `network_policy: none` opt-in remains `--network=none`.
- The **Kubernetes tier (T3 — provider shipped, FAR-1051)** remains the
  cluster-native bounded answer: run Farna Control's runner on your cluster and
  bound the workspace with your NetworkPolicy, RBAC (role-based access
  control), and admission policy. Its kind conformance gate is green
  (FAR-1053) but does not exercise workload identity or NetworkPolicy
  enforcement, and the scheduled managed-cluster leg has not run yet
  (`docs/deployment/k8s-conformance-parity.md`).
- The managed-sandbox tier (**T2a / E2B**) enforces node-level `egress_policy:
  selected` with its `egress_allowlist` inside the sandbox using the
  fail-closed policy script; it is not mediated by this Docker egress
  mediator.
- The bridge-isolation caveat (§3 of this doc), the socket proxy's
  accident-prevention-not-containment position, and the hardening defaults
  carry over unchanged — see
  `docs/security/bundled-runner-trust-boundary.md`.

**In one line:** T2b gives you T1's convenience on metal you rent, with
mediated Docker egress once the mediator and internal network run on that
engine; cluster controls remain T3's job and in-sandbox allowlisting remains
T2a's.

## 6. References

- `docs/security/bundled-runner-operator-guide.md` – §5 network shape,
  §6 reconciler, §7 verifying the install, §8 remote engine (TLS/mTLS,
  escape hatch, loopback exemptions), §10 health probe + concurrency
  preflight.
- `docs/security/bundled-runner-trust-boundary.md` – egress position,
  accepted no-bounded-egress gap, bridge-isolation caveat, allowlist
  table, FAR-1038 TLS matrix.
- `docs/operations/network-egress.md` – Farna Control's own outbound-egress
  audit (components, not sandbox workspaces).
- `deploy/compose/runner.yml` – the shipped socket-proxy and egress-mediator
  overlay: `modulo-runner-workspace`, `farna-egress-control` and the internal
  `farna-runner-mediated` network declarations.
