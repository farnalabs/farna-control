# Version Manifest

The pinned version manifest at `backend/src/farna/version_manifest/manifest.yaml` is the single source of truth for the reference-stack declarations: supported stack tuples, the component inventory and digests, the bundled Farna Router digest, the named Beta proof bindings, the CI cell matrix base cell and the capability declarations. The control plane and worker components reference the product version from `backend/pyproject.toml` through `version_source` rather than duplicating it. The tables under [Generated tables](#generated-tables) are generated from the manifest and must not be edited by hand.

## Regenerate and check

Run the drift check from the repository root:

```bash
uv run --project backend python scripts/generate_version_manifest_tables.py
```

The check exits 0 only when the committed generated block equals a fresh render of the manifest. A hand-edited table, a missing marker, a malformed manifest or an invalid manifest entry fails with exit 1. Regenerate the committed tables with:

```bash
uv run --project backend python scripts/generate_version_manifest_tables.py --write
```

The same drift check runs in CI through the backend architecture suite in `backend/tests/architecture/test_version_manifest_tables.py` when backend files change.

## Validation rules

- A supported stack tuple must record exact numeric versions for language, toolchain, package manager, test and lint tooling, plus a support window, repository probe outcome, declined outcome and a passing proof cell. A tuple missing any of these fails generation with a named error. A tuple that is not ready to be called supported must instead be recorded with a not-yet-supported or planned status and a reason, so it stays out of the supported table.
- A component boundary must be one of the reference stack boundaries: control plane, worker, PostgreSQL, queue, runner service, per-run job container, enforcement sidecar and the bundled Farna Router gateway. A present component must record a literal version, a version source or a digest. A recorded digest must be `sha256:` followed by 64 lowercase hexadecimal characters. A component without a recorded digest is shown as not pinned.
- The CI cell matrix declaration must name its single base end-to-end cell with an id, a name, a packaging shape and a stack tuple id that resolves to a declared stack tuple in the manifest.
- A Beta proof binding must name a port from the closed port set, an adapter and a contract version. The manifest must name the Beta proof tracker and source-host bindings; a duplicate port binding or an unknown port fails validation.
- A capability delta must record its port, adapter, capability, requirement (`required` or `optional`), reason and effect. An entry missing any field fails validation.
- An adapter capability manifest must record its port, adapter and contract version. A supported entry must record a proof reference; a pending entry must state why it is pending.

## Deferred pins

The manifest records these gaps explicitly rather than inventing values or claiming unsupported capability:

- The Python with uv and pytest stack tuple is the Beta proof tuple, but exact tuple versions, support-window wording, probe outcome, declined outcome and the passing proof cell are recorded by the release ticket that ships the tuple. Until then it is listed under declared stack tuples not yet supported, never as supported.
- The TypeScript with pnpm and vitest stack is deferred to v1 and is not supported.
- Component image digests are not pinned by the current repository configuration. They are shown as not pinned and recorded when the packaging pins them.
- The bundled Farna Router gateway is declared as a pending component with a null digest. Its digest is recorded here when the router packaging work pins the wrapped MIT gateway.
- The current queue component is Redis 8 (AGPLv3, RSALv2 or SSPLv1). The reference stack licence policy blocks Redis 8 and replaces it with Valkey or drops Redis before Beta; the component inventory notes this gap instead of hiding it.

## Generated tables

<!-- version-manifest:begin -->

### Supported stack tuples

No supported stack tuples are claimed yet. A tuple is listed here only when the manifest records exact versions for every tuple tool, a support window, the repository probe outcome, the declined outcome and a passing proof cell.

### Declared stack tuples not yet supported

| Stack | ID | Milestone | Status | Language | Toolchain | Package manager | Test | Lint | Support window | Repository probe | Declined outcome | Proof cell | Reason not supported |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Python with uv and pytest | python-uv-pytest | Beta | not_yet_supported | pending | pending | pending | pending | pending | pending | pending | pending | pending | Exact tuple versions, support-window wording and a passing end-to-end proof cell are not recorded yet; the release ticket that ships the tuple records them before it is listed as supported. |
| TypeScript with pnpm and vitest | typescript-pnpm-vitest | v1 | planned | pending | pending | pending | pending | pending | pending | pending | pending | pending | Deferred to v1; exact tuple versions, support window and proof cell are recorded when the TypeScript stack ships. |

### Component inventory

| Component | ID | Version | Digest | Licence | Status | Pin source / pending reason |
| --- | --- | --- | --- | --- | --- | --- |
| Control plane | control_plane | source: backend/pyproject.toml [project].version | not pinned | BUSL-1.1 | present | published image ghcr.io/farnalabs/farna-control |
| Worker | worker | source: backend/pyproject.toml [project].version | not pinned | BUSL-1.1 | present | runs the shared backend image |
| PostgreSQL | postgres | 16-alpine | not pinned | PostgreSQL | present | docker-compose.yml image tag; bundled native build pins 16.15 in scripts/bundle-versions.env |
| Queue | queue | 8-alpine | not pinned | AGPLv3 / RSALv2 / SSPLv1 | present | docker-compose.yml image tag; bundled native build pins 8.0.2 in scripts/bundle-versions.env; The current stack uses Redis 8; the reference stack licence policy blocks Redis 8 and replaces it with Valkey or drops Redis before Beta. |
| Runner service | runner_service | not recorded | not pinned | BUSL-1.1 | pending | Existing runner-opencode image is published by the release pipeline and resolved to a digest at release time; The Beta reference runner image (digest-pinned, baking pi, Node 22.22 or later, the bootstrapper, the enforcement point and the policy bundle) is not built yet. |
| Per-run job container | per_run_job_container | not recorded | not pinned | BUSL-1.1 | pending | Starts from the same digest-pinned reference runner image as the runner service, which is not built yet. |
| Enforcement sidecar | enforcement_sidecar | not recorded | not pinned | BUSL-1.1 | pending | Not yet delivered in the reference stack; it carries the enforcement point and policy bundle for each job container. |
| Farna Router gateway | farna_router | not recorded | not pinned | MIT (wrapped gateway); BUSL-1.1 (wrapper) | pending | Not yet bundled in this repository; the router packaging work pins the wrapped MIT gateway by digest and records that digest here. |

### Beta proof bindings

| Role | Port | Named binding | Contract version |
| --- | --- | --- | --- |
| beta_proof | tracker | linear | 1.0 |
| beta_proof | source_host | github | 1.0 |

### Adapter capability manifests

| Port | Adapter | Contract version | Required capabilities | Optional capabilities | Status | Proof / pending reason |
| --- | --- | --- | --- | --- | --- | --- |
| tracker | linear | 1.0 | ticket.link, ticket.read, ticket.write | - | supported | conformance-kit:tracker:sha256:8f9b1b34b70c0661f0e754b09ddf8363f0c1be34f7418646776ad74970271a8c:1.0 |
| source_host | github | 1.0 | branch.create, commit.create, pull_request.create, pull_request.read, repo.read | repo.write | supported | conformance-kit:source_host:sha256:1140c2079c225733fb25491975e82efe5b29315860bd34f311b315be198417d5:1.0 |

### Capability deltas

| Port | Adapter | Capability | Requirement | Reason | Effect |
| --- | --- | --- | --- | --- | --- |
| tracker | linear | work_item.list | optional | The Linear tracker binding is bound by issue reference and does not list work items. | The run proceeds without work-item listing; ticket read, link and write remain available. |

### CI cell matrix base cell

| Cell | ID | Stack | Packaging shape |
| --- | --- | --- | --- |
| Beta reference stack base end-to-end cell | beta-reference-stack-base | python-uv-pytest | Linux amd64, Docker Engine, Compose v2, one host, one runner |

<!-- version-manifest:end -->
