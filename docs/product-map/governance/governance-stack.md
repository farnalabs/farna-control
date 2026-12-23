---
id: feat-governance-stack
prd: N/A
adr: []
code:
  - frontend/src/views/GovernanceStackView.vue
  - frontend/src/manifest.yaml
  - frontend/src/config/navigation.ts
  - frontend/src/router/index.ts
unit-tests:
  - frontend/src/__tests__/GovernanceStackView.spec.ts
bdd: []
delivery-tasks: []
depends-on: []
status: partial
---

# Governance Stack (`/governance`)

A read-only, navigable **Governance Stack** page that expresses the
organization's agentic stack as one hierarchy of levels. Each level shows what
exists today in Farna Control's own primitives, with a live count and a
configured/empty/restricted state, and deep-links to the management surface
for that level.

This is naming and composition, not a new engine. Every level is backed by an
entity and a list API that already exists; the page composes those existing
endpoints client-side (the established `SettingsMcpView` / `AdminCostControlsView`
pattern). There is **no new backend endpoint, no migration, and no API-schema
change**, so `pnpm run generate:api` is not required.

## The seven levels

| # | Level | Farna Control primitive | Backing API | Management surface |
|---|---|---|---|---|
| 1 | Models | Model Backends | `GET /api/v1/model-backends` | `/admin/model-backends` |
| 2 | Tools | Connectors | `GET /api/v1/connectors` | `/admin/connectors` |
| 3 | MCP | MCP access surface: OAuth clients + API keys | `GET /api/v1/mcp/oauth/clients`, `GET /api/v1/api-keys` | `/settings/mcp` |
| 4 | Agent definitions | Agent definitions (prompt templates, runner configuration) | `GET /api/v1/agents` | `/library` (no dedicated page) |
| 5 | Commands | Composite templates + library primitives | `GET /api/v1/composite-templates`, `GET /api/v1/libraries` | `/library` |
| 6 | Autonomy | Earned-autonomy ladder per pipeline | `GET /api/v1/pipelines` | `/pipelines` |
| 7 | Telemetry | Observability: OTel export + error dashboard + notification endpoints | `GET /api/v1/settings/observability`, `GET /api/v1/errors`, `GET /api/v1/notifications` | `/settings/observability`, `/admin/errors`, `/admin/notification-delivery` |

## Behaviors

- [x] `/governance` renders the seven-level hierarchy as one read-only
      inventory, each level composing an existing list API client-side.
      <!-- behaviour: governance-stack-01 | tests: none -->
- [x] Each level loads independently and shows a live count plus a
      configured/empty state, or its own `restricted` (402 feature-gated / 403
      permission) state, or a retry-able per-level error state. One level's
      failure or restriction never blanks another level or the page.
      <!-- behaviour: governance-stack-02 | tests: none -->
- [x] A level never publishes a count or a configured/empty verdict it has
      not read. Level 7 aggregates three sources; its two enrichment reads
      (error groups, notification endpoints) stay best-effort, but an
      unreadable one now contributes UNKNOWN instead of `0`, so the level
      shows neither a total it cannot compute nor an `Empty` badge it cannot
      support: nothing readable and nothing configured renders `Unknown` with
      a `count unavailable` label, a configured OTel export renders
      `Configured` with the same label, and the per-source detail line still
      names every number it did read.
      <!-- behaviour: governance-stack-03 | tests: none -->
- [x] Levels deep-link to their existing management surfaces (the table above).
      <!-- behaviour: governance-stack-04 | tests: none -->
- [x] Level 3 (MCP) today is what Farna Control *serves* to agents (OAuth clients,
      API keys); Level 4 (Agent definitions) is the Agent definitions Farna Control dispatches; Level 5
      (Commands) is a rename over composite templates + library primitives.
      <!-- behaviour: governance-stack-05 | tests: none -->
- [x] Level 6 (Autonomy) summarizes the pipeline list as total pipelines plus
      the distribution across the three rungs from `earned_autonomy_level`,
      falling back to `default_autonomy_level` when earned is null.
      <!-- behaviour: governance-stack-06 | tests: none -->
- [x] The rung distribution is read across EVERY page of
      `GET /api/v1/pipelines` (keyset `next_cursor`, `page_size=100`, bounded
      at 20 pages), so the three rungs always sum to the pipeline total the
      count beside them shows: a single-page read put "150 pipelines" above a
      ladder that summed to 100, because `page_size` is capped at 100 while the
      count comes from `total`.
      <!-- behaviour: governance-stack-07 | tests: none -->
- [x] A failure on any page after the first fails the autonomy level (its
      own retry-able error state) instead of publishing a partial ladder; only
      the `has_more`-with-no-`next_cursor` case and the page budget are treated
      as truncation, and either one renders the `autonomy_detail_partial`
      string ("… (first {sampled} of {total} pipelines)") rather than a
      prefix dressed up as the whole ladder.
      <!-- behaviour: governance-stack-08 | tests: none -->
- [x] Count labels pluralize through vue-i18n's named-`count` form, and the
      spec asserts the rendered text EXACTLY (singular forms included): a
      `toContain` assertion also matches an unpluralized pipe-joined message,
      so containment alone proved nothing about pluralization.
      <!-- behaviour: governance-stack-09 | tests: none -->
- [x] Plan-gated levels reuse the same `FeatureGate` as their management page
      (`model_backend_management`, `plugin_management`, `mcp_server`,
      `observability`); every user-facing string is i18n-backed and per-level
      status regions use `role="status"` / `aria-live` (assertive for errors).
      <!-- behaviour: governance-stack-10 | tests: none -->
- [x] Covered by the `GovernanceStackView` Vitest spec.
      <!-- behaviour: governance-stack-11 | tests: none -->

## Known Gaps

- Upstream MCP-server inventory and a pinned tool-definition allowlist are not
  yet governed (planned for Beta); the MCP card states the boundary and draws
  no fabricated data.
- An org-wide inventory of agents Farna Control did not dispatch is not yet governed
  (planned for Beta); the Agent definitions card states the boundary.
- The interactive earned-autonomy panel and promote/demote controls are out of
  scope here (a separate slice); this surface is a readout only.
- The telemetry level's single count sums error groups and notification
  endpoints into one "telemetry destinations" number, and
  `GET /api/v1/errors` is called unfiltered, so historical resolved error
  groups count toward it. The per-source breakdown in the detail line is the
  accurate reading; splitting the count per source needs a decision on what a
  "telemetry destination" is. An unreadable source no longer fabricates a
  value (2026-11-17): its contribution is unknown, so the count is withheld
  and the level says so.

## QA History

- 2026-11-17 (improve-architecture). Fixed MAJOR (fabricated state): the
  telemetry level's two best-effort reads were folded in with
  `(errorGroups ?? 0) + (endpoints ?? 0)`, so a 402/403/transport failure on
  either source was published as a ZERO contribution – a partial read was
  rendered as the level's whole destination count (`2 notification endpoints`
  with the error dashboard unreadable printed "2 telemetry destinations"),
  and with the OTel export unconfigured the collapsed zero also published an
  `Empty` badge for a state nothing had read. The loader now distinguishes
  KNOWN from UNKNOWN: an unreadable source contributes `null`, the aggregate
  count is published only when both sources were read, and the level gains an
  explicit `Unknown` badge state (with the i18n key `state_unknown`) plus a
  `count_unavailable` label for the aggregate it cannot compute; a configured
  OTel export keeps the `Configured` badge and still withholds the count, and
  the detail line keeps reporting each source's own value or `unavailable`.
  Proved by three new Vitest specs that fail on the previous component
  (`2 telemetry destinations` / `Empty` / `0 telemetry destinations`) and pass
  now, with the existing enrichment-degradation specs unchanged. 28 Vitest
  specs pass, `eslint` and `vue-tsc --noEmit` are clean.
- 2026-11-02 (improve-architecture). Fixed MINOR (product-map completeness and
  structural blind spot): `/governance` shipped with NO `elements:` inventory in
  the manifest and was absent from `OWNED_PAGES` in
  `backend/tests/architecture/test_product_map_consistency.py`, so both halves
  of the element guard exempted it - its controls were invisible to Assistant's
  `search_documentation` indexer and `/api/v1/manifest`, and a future control
  could not be caught. Registered the page root (`governance-stack`) and level
  list (`governance-levels`) testids plus the shared plan-gate surface
  (`feature-gate*`, `lock-icon`) that the four gated levels render, added
  `/governance` to `OWNED_PAGES`, and added
  `test_every_mapped_route_owns_a_component_closure` so a mapped route can no
  longer be silently omitted (deprecated compatibility URLs are recorded as
  aliases of the route that owns their component). The dynamic per-level
  testids (`governance-level-<id>`, `governance-level-<state>-<id>`) remain
  template-composed and are exercised by the Vitest spec.
- 2026-10-14 (improve-architecture, first pass on this entry; the entry had
  never been through one). Fixed MAJOR: level 6 read a single 100-item page of
  `/api/v1/pipelines` and reported the rung distribution from it while taking
  the count from `total`; with more than 100 pipelines the ladder contradicted
  the count printed above it, and a failure on any later page was invisible.
  Now walks the keyset cursor (bounded, truncation-labelled). Fixed MINOR: the
  view carried a hand-written `PipelineAutonomyFields` interface and an
  `as unknown as` cast justified by a comment claiming
  `earned_autonomy_level` / `default_autonomy_level` were absent from the
  generated `schema.ts`; both have been in `schema.ts` (PipelineResponse)
  since it was regenerated, so the cast is gone and the field names are now
  checked by `vue-tsc`. Fixed MINOR (vacuous coverage): the count assertions
  were `toContain`, which a pipe-joined unpluralized message satisfies; they
  now assert exact rendered text, with a singular-form case. Verified against
  the code: the four plan-gate names claimed here match the management pages'
  own `FeatureGate`s; all ten backing endpoints exist with the response shapes
  the view assumes (envelope `total` for models/tools/agents/commands/
  autonomy, arrays for OAuth clients / API keys / notification endpoints);
  `page_size` is capped at 100 server-side (the truncation's root cause); and
  named-`count` pluralization does resolve through vue-i18n's
  `getPluralIndex`. 24 Vitest specs pass.

## Data sources

All values are read live from the list endpoints in the table above; counts use
the `items`/`total` pagination envelope each list endpoint already returns. No
data is fabricated for an ungoverned surface: a level whose backing primitive
does not yet exist carries a clearly-labelled "not yet governed" note instead
of a number.
