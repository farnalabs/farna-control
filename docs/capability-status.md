# Capability status

**As of:** 2026-12-12, version 0.4.10 (pre-1.0 alpha).

Farna Control is broad on purpose: it spans identity, pipeline execution, sandboxes, model and tool integrations, and governance evidence. Breadth without a status key reads as overengineering, so this page states, for each major subsystem, whether it is load-bearing today, an exploratory preview, or planned. It is a status map, not marketing. Every label is grounded in the code, the product map (`docs/product-map/`) and the frontend manifest (`frontend/src/manifest.yaml`), and the release docs at the date above.

This page complements three others and does not replace them: [`architecture.md`](architecture.md) describes how each subsystem works, [`alpha.md`](alpha.md) defines the alpha exit gate, and [`product-map/README.md`](product-map/README.md) tracks per-behaviour coverage. Where a claim here rests on a product-map entry, that entry's id is named.

## How to read the labels

- **STABLE** - shipped and load-bearing; on by default, or gated as a normal product feature (plan tier or feature flag). Its product-map behaviours are ticked, and the product-map gate (`backend/tests/architecture/test_behaviour_bindings.py`) requires each ticked behaviour to cite an automated test. STABLE does not mean a frozen interface: before 1.0 the HTTP API, database schema and configuration keys can still change (see the warning in the repo `README.md`).
- **EXPERIMENTAL** - code exists and can be exercised, but it sits behind a developer-mode preview (a `visibility: private_preview` route in `frontend/src/manifest.yaml`), an opt-in flag, or is deliberately not yet presented as a supported surface. Its interface or behaviour may change or be withdrawn.
- **PLANNED** - not offered yet; on the roadmap for a later milestone.

Note that `covered`, `partial` and `gap` are a separate, derived product-map status (`status:` in each `docs/product-map/` entry, derived from behaviour bindings - see `docs/product-map/README.md`), not the same axis as the labels above. A subsystem can be STABLE (load-bearing) while its product-map entry still derives `partial`, because some ticked behaviours have no proving test yet. Where that is the case it is stated in the row, and `docs/product-map/unbound-behaviours.md` lists the unbound behaviours per entry.

**Milestone** is the release stage a subsystem sits in or is targeted at. **Alpha** is the current pre-1.0 stage (0.x). **Beta** and **v1** are later; **Later** is unscheduled. A subsystem whose full form ships at Beta but has a working preview today is shown as "EXPERIMENTAL (Beta preview)".

## Status map

| Subsystem | Status | Milestone | Why, and where it is grounded |
|---|---|---|---|
| Auth: password and JWT sessions | STABLE | Alpha | Password sign-in, JWT sessions, invitations and forced password change ship; `feat-auth` is covered (`backend/src/farna/auth/jwt.py`). |
| Auth: OIDC and SAML SSO | STABLE | Alpha | Service-provider OIDC and SAML sign-in ship and the SSO router is mounted (`backend/src/farna/api/main.py`); `feat-core-oidc-integration` is `covered`, while `feat-core-saml-integration` derives `partial` (8 ticked sign-in behaviours have no proving test yet) and the SSO provider UI, `feat-sso`, derives `partial` (15 UI behaviours have no proving test yet) (`docs/product-map/unbound-behaviours.md`). Plan-gated: SSO administration is a Team-tier surface. SAML single logout is not implemented (see below). |
| Auth: SCIM provisioning | PLANNED | Beta | Built and tested, but disabled by default: the `/scim/v2` router mounts only when `FARNA_CONTROL_SCIM_ENABLED` is set (`backend/src/farna/api/main.py`), and `docs/product-map/auth/scim-provisioning.md` states it is planned for Beta. Not offered today. |
| Teams and RBAC | STABLE | Alpha | Organizations, teams, and team visibility enforcement at pipeline save and run ship; `feat-teams` is `covered` and `feat-teams-org-entity` derives `partial` - the latter's behaviours are ticked but 10 have no proving test yet (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/auth/team_rbac.py`, `backend/src/farna/core/team_visibility.py`). Team management is a Team-tier surface. Teams are a visibility grouping, not a credential trust boundary. |
| Pipelines and execution | STABLE | Alpha | The visual pipeline editor, LangGraph execution, immutable run snapshots, node types and run history ship; `feat-pipelines` derives `partial` (2 ticked behaviours have no proving test yet) and `feat-runs` derives `partial` (7 have none) (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/core/pipeline_engine/`). Recovery is per run and per node; there is no pipeline-level batch recovery. |
| Sandbox execution: E2B, Docker, Kubernetes | STABLE | Alpha | Three runner packagings plus a Kubernetes provider sit behind the RuntimeProvider abstraction; `feat-runtime` derives `partial` - its behaviours are ticked but 4 have no proving test yet (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/core/runtime_provider/`). E2B and Docker (bundled runner / remote Docker) are the primary tested paths. Kubernetes ships and the Helm chart was validated end to end on EKS; the scheduled managed-cluster conformance run and Kubernetes recovery are not yet validated (`README.md`). |
| MCP server (remote MCP endpoint) | STABLE | Alpha | The remote MCP server at `/mcp` (HTTP + SSE), its OAuth and setup routes, and the MCP tool surface ship; `feat-mcp` derives `partial` - its behaviours are ticked but 9 have no proving test yet (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/api/mcp_server.py`). Governing an inventory of third-party MCP servers is not built yet (Beta). |
| Model backends | STABLE | Alpha | The model-backend hub and 26 provider adapters plus a stub ship; `feat-model-backends` is covered (`backend/src/farna/model_backends/`). Per-provider depth is not uniform and is reported by a per-integration validation level (unit-only to canary-green), which is the detail behind this one-line status. |
| Connectors | STABLE | Alpha | 41 connectors and the shared connector hub ship behind the SSRF-safe egress guard; `feat-connectors` derives `partial` - its behaviours are ticked but 6 have no proving test yet (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/connectors/`). Per-connector depth varies and is tracked by the same validation-level system. |
| Audit and evidence | STABLE | Alpha | Every organization gets an append-only, hash-chained audit log, and a run can be exported as offline-verifiable Ed25519 evidence; `feat-audit` is `covered`, `feat-evidence` derives `partial` (8 ticked behaviours have no proving test yet; `docs/product-map/unbound-behaviours.md`), and the `README.md` lists the audit log as dependable. The audit viewer/export and organization-scale evidence are Team-tier; a single run's evidence pack is available on Community. |
| Cost controls | STABLE | Alpha | Spend tracking, cost components, spend limits and a per-pipeline circuit breaker ship; `feat-costs` is covered (`backend/src/farna/api/routes/costs.py`, `backend/src/farna/core/cost_controller/`). Enforcement is reactive at run finalization, with no pre-flight cost estimate. Admin spend limits are Team-tier. |
| Run and cost analytics | STABLE | Alpha | Bucketed run, cost, capacity and concurrency analytics over the daily facts table ship; `feat-analytics` is covered (`backend/src/farna/api/routes/analytics.py`) behind the `analytics_page` feature flag. Per-organization rate limiting is a best-effort in-memory window. |
| Eval system | STABLE | Alpha | The post-node eval engine and its six eval types ship; `feat-evals` derives `partial` - its behaviours are ticked but 15 have no proving test yet (`docs/product-map/unbound-behaviours.md`; `backend/src/farna/core/eval_engine/`). Treat `model_judge` as a soft signal and `human_set` as the trustworthy correctness path (`docs/evals.md`). |
| System maps | EXPERIMENTAL (Beta preview) | Beta | Bounded visual authoring of delivery system maps ships behind the default-off `system_maps` flag, and the UI is a developer-mode preview until Beta; `feat-system-maps` is `partial` and its entry states it ships at Beta (`docs/product-map/pipelines/system-maps.md`). |

The legacy Lifecycle Maps feature is retained for internal Farnalabs dogfood only (`docs/product-map/pipelines/lifecycle-maps.md`); the system-maps design plan formally drops the deprecated `lifecycle_maps` tables at v1 (`docs/system-maps.md`, section 9.4).

## Preview and exploratory surfaces

These are the developer-mode preview surfaces (`visibility: private_preview` in `frontend/src/manifest.yaml`) plus the two `partial` features. They exist and can be used, but they are not presented as stable product.

| Surface | Status | Why |
|---|---|---|
| Risk assessment (`/risk-assessment`) | EXPERIMENTAL | Developer-mode preview; `feat-risk-assessment` derives `partial` - its backend behaviours are bound, but three frontend rendering behaviours (`risk-assessment-01`, `-04`, `-05`) have no proving test yet (`docs/product-map/unbound-behaviours.md`). |
| Determination (`/determination`) | EXPERIMENTAL | Draft, review, compare and rerun of pipeline proposals; preview, and activating a proposal is deliberately out of scope. |
| Output Diff (`/runs/diff`) | EXPERIMENTAL | Developer-mode preview output-diff view over `feat-runs`. |
| Assistant (`/assistant`, `/admin/assistant`) | EXPERIMENTAL | Requires developer mode and the runner role; browser driving was removed. |
| Operator controls: Runtime Config, Rate Limits (`/settings/runtime-config`, `/settings/rate-limits`) | EXPERIMENTAL | Developer-mode preview operator controls over `feat-runtime`. |
| Observability settings (`/settings/observability`, `/settings/error-forwarders`, `/settings/monitoring`) | EXPERIMENTAL | Developer-mode preview settings; the observability exports themselves are documented in `docs/observability.md`. |
| Compliance evidence index (`/admin/compliance/evidence-index`) | EXPERIMENTAL | Developer-mode preview over the versioned control mapping. |
| Feedback inbox (`/feedback/inbox`) | EXPERIMENTAL | Developer-mode preview surface. |
| Plugins (`/admin/plugins`) | EXPERIMENTAL (partial) | The plugin registry is read-only and plugin lifecycle is pip-managed; the UI is a preview (`feat-plugins` is `partial`). |
| Product analytics / telemetry (`/admin/product-analytics`) | EXPERIMENTAL (partial) | The consent-gated telemetry switch and daily dump ship; in-product usage analytics and export do not (`feat-product-analytics` is `partial`). |

## Planned, not built

The following are on the roadmap but not delivered. They are listed so a reader does not mistake an adjacent shipped surface for the planned one.

- **SCIM provisioning** - built but disabled; planned for Beta (see the main table).
- **SAML single logout (SLO)** - not implemented (`feat-sso` deferrals).
- **System-map authoring over MCP, and rescanning discovery into an existing draft** - REST and `farna-control apply` (a `KIND_SYSTEM_MAP` entity) already author maps, but MCP exposes only discovery and overview (no authoring, publish, diff, restore or revision-history tools), and discovery is create-only with no re-scan/reconciliation into an existing draft (`docs/product-map/pipelines/system-maps.md` Known Gaps).
- **Improvement-loop dispatch: runtime, budgets and concurrency** - planned for Beta 3 (`feat-system-maps` deferrals).
- **Autonomy: automatic demotion and promotion-as-gate** - not built; the earned level moves manually today (`feat-hitl` deferrals).
- **Governing upstream MCP-server and non-dispatched-agent inventories** - Beta (`feat-governance-stack` deferrals).
- **Windows native installer** - Beta scope; macOS and Linux native installs ship (`docs/product-map/infra/native-single-install.md`).

## What this map does not assert

- **Per-integration depth is not uniform.** Rather than assert one maturity level for all 26 model backends and 41 connectors, each integration carries a validation level (unit-only, contract-recorded, self-hosted-e2e or canary-green) surfaced by the integration-status API. That per-integration signal is the detailed truth behind the one-line statuses above.
- **No interface is frozen before 1.0.** The HTTP API, schema and configuration keys are explicitly not a stability contract yet (`README.md`). "STABLE" here means load-bearing and tested, not changeless.
