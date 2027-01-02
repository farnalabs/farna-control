---
id: feat-library
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/library.py
  - frontend/src/views/CollectionCreateView.vue
  - frontend/src/views/CollectionDetailView.vue
unit-tests:
  - backend/tests/unit/core/library_service/test_contribute.py
  - backend/tests/unit/api/test_library_collection.py
  - backend/tests/unit/api/test_library_primitive_masking.py
  - backend/tests/unit/library_service/test_notify_importers.py
  - backend/tests/unit/library_service/test_ratings.py
  - backend/tests/unit/library_service/test_composite_library.py
bdd:
  - backend/tests/bdd/features/library/browse.feature
  - backend/tests/bdd/features/library/copy_to_adapt.feature
  - backend/tests/bdd/features/library/ratings.feature
  - backend/tests/bdd/features/library/tiering.feature
  - backend/tests/bdd/features/library/auto_update.feature
  - backend/tests/bdd/features/library/schemas.feature
  - backend/tests/bdd/features/composites/composite_library.feature
  - backend/tests/bdd/features/workflows/import.feature
  - backend/tests/bdd/features/workflows/export.feature
  - backend/tests/bdd/steps/test_library.py
  - backend/tests/bdd/features/library/contribute.feature
  - backend/tests/bdd/steps/test_library_contributions.py
  - backend/tests/bdd/steps/test_schemas.py
  - backend/tests/bdd/steps/test_composites.py
  - backend/tests/bdd/steps/test_workflows.py
depends-on:
  - feat-pipelines
  - feat-schemas
status: covered
---

# Pipeline Template Library

The library (`/library`, `/library/:id/create-pipeline`) is the reusable-primitive and
pipeline-template surface. Primitives (agents, schemas, workflows, connectors) are listed,
type-filtered, searched and detail-viewed; built-in primitives are copied into the org and
adapted (forked) with an owner team; org-internal contribution and ratings apply, and
each primitive carries an integration tier (native / preview / in_dev) per ADR 010.
Library collections (FAR-760) are authored at `/library/collections/new` and viewed at
`/library/collections/:id`, gated behind the `library_collection` feature flag.

## Behaviors

- [x] Primitives list with `primitive_type`, `source` (local/registry/modulo), and `search`
      filters, plus single-primitive detail (`browse.feature`)
      <!-- behaviour: library-01 | tests: backend/tests/bdd/features/library/browse.feature -->
- [x] Copy-to-adapt: POST `/api/v1/libraries/{id}/adapt` copies a built-in primitive
      locally with `forked_from` set, supports an optional `owner_team_id`, returns 404 for
      a missing primitive, and MCP copy requires the runner role (403 for viewers)
      (`copy_to_adapt.feature`)
      <!-- behaviour: library-02 | tests: backend/tests/bdd/features/library/copy_to_adapt.feature -->
- [x] Ratings on library primitives are exercised (`ratings.feature`)
      <!-- behaviour: library-03 | tests: backend/tests/bdd/features/library/ratings.feature -->
- [x] Tier classification: an explicit tier (preview) persists on create, omitting the
      tier defaults to native, `in_dev` primitives are excluded from the default listing,
      `include_in_dev=true` reveals them only to authorized roles (403 for viewers)
      (`tiering.feature`)
      <!-- behaviour: library-04 | tests: backend/tests/bdd/features/library/tiering.feature -->
- [x] Fixture contributions are exercised end to end through
      `/api/v1/library/contribute` (`contributions.py`): a `draft` is created (201),
      missing fields are rejected 422, a draft is submitted to the `review_queue`,
      a non-draft submit is 409, a published contribution is versioned into a fresh
      `draft` (201, 409 on a draft original), and contributions/versions are
      listed (`contribute.feature`, `test_library_contributions.py`)
      <!-- behaviour: library-05 | tests: backend/tests/bdd/features/library/contribute.feature, backend/tests/bdd/steps/test_library_contributions.py -->
- [x] Library-schema seeding and dogfood schemas underpin create-pipeline from a template
      (`library/schemas.feature`, `test_schema_seeds.py`)
      <!-- behaviour: library-06 | tests: backend/tests/bdd/features/library/schemas.feature, backend/tests/unit/library/test_schema_seeds.py -->
- [x] Composite library primitives are saved/browsed/adapted, and the create and update
      boundaries validate the composite graph body: a `composite` primitive's
      `content_json` must carry `nodes` and `edges` lists, so an empty or structurally
      missing payload is rejected 422 at the route layer instead of persisting (or
      mutating into) a broken primitive
      (`composites/composite_library.feature`, `LibraryPrimitiveCreate` /
      `LibraryPrimitiveUpdate` handling in `api/routes/library.py`,
      `test_library_routes.py`)
      <!-- behaviour: library-07 | tests: backend/tests/bdd/features/composites/composite_library.feature, backend/tests/unit/api/test_library_routes.py -->
- [x] Composite library-primitive credential masking (FAR-1380): the shared
      `LibraryPrimitiveResponse._mask_composite_graph_credentials` validator masks
      credential-bearing node fields inside a **composite** primitive's `content_json`
      on every read surface - library list/get/create/patch/delete/restore/adapt and
      the fixture contributions list - and the MCP `modulo://library/{type}/{slug}`
      resource masks composite nodes before rendering; non-composite primitives pass
      through byte-identical. The FAR-1374 sentinel rule applies on write:
      `POST /api/v1/libraries` and `PATCH /api/v1/libraries/{id}` resolve a submitted mask echo
      against the stored sub-graph (`resolve_and_reject_mask_sentinels`) and refuse an
      unmappable sentinel with 422 `COMPOSITE_SUBGRAPH_MASKED_CREDENTIAL`, and a
      masked-read → patch round-trip preserves the stored secret
      (`backend/tests/unit/api/test_library_primitive_masking.py`,
      `api/routes/library.py`, `api/mcp_server.py`)
      <!-- behaviour: library-08 | tests: backend/tests/unit/api/test_library_primitive_masking.py -->
- [x] Library collections (FAR-760): a `library_collection` primitive can be created as a
      draft (201), its manifest pins updated while draft, and published (200) – invalid
      pins, duplicate pins, an empty manifest and more than `MAX_COLLECTION_PINS` are
      rejected 422, a duplicate slug is 409, mutating a non-collection or non-draft
      primitive is 400; the `library_collection` flag gates AUTHORING only (create,
      update, publish and version-create 404 when it is off) and never consumption -
      install, uninstall, the install reads and the update preview/upgrade stay
      ungated, so a default organisation can install, update and remove a shipped
      collection; write requires the operator role
      (`backend/tests/unit/api/test_library_collection.py`,
      `frontend/src/views/CollectionCreateView.vue`,
      `frontend/src/views/CollectionDetailView.vue`)
      <!-- behaviour: library-09 | tests: backend/tests/unit/api/test_library_collection.py -->
- [x] Workflow export (`export.feature`) serializes a pipeline into a `.modulo.zip` /
      signed YAML bundle with org-private fields stripped (owner_team_id, visibility,
      credentials/ciphertexts, env secrets) and preserves the configuration surface
      (`core/workflow_import_export/__init__.py`: `export_pipeline_bundle` /
      `export_pipeline_bundle_v2`)
      <!-- behaviour: library-10 | tests: backend/tests/bdd/features/workflows/export.feature -->
- [x] Workflow import (`import.feature`) is covered by executing BDD driving the real
      two-phase REST surface – `POST /api/v1/libraries/import/analyse` resolves every
      bundle reference (connector types to the org's local instances, schemas by
      abstract_name, model backends by name) and detects pipeline-name conflicts with a
      disambiguation suffix suggestion, then `POST /api/v1/libraries/import/confirm`
      materializes the pipeline (200 `imported`); a tampered (non-JSON) bundle is
      rejected 400 "Invalid bundle JSON" without creating entities. Only the DB
      read/materialization seams are patched (`test_workflows.py`)
      <!-- behaviour: library-11 | tests: backend/tests/bdd/features/workflows/import.feature, backend/tests/bdd/steps/test_workflows.py -->
- [x] Create Pipeline wizard (FAR-3645): for a workflow template whose
      `content_json.nodes` names agent steps and an organisation with more than one
      usable model backend (active, credentialed, not `in_dev`, org-visible), the
      wizard offers a required Model backend select loaded from
      `GET /api/v1/model-backends` (every page is fetched, and a read that cannot be
      completed surfaces an inline error with Retry rather than looking like "no
      backends") and sends the chosen id as `model_backend_id`; Create is blocked for
      an agent-step template while the list read is in flight or after it fails,
      while a template with no agent steps creates without waiting for the list;
      exactly one usable backend or zero usable backends shows no select and keeps
      the automatic path; the success notice's View pipeline link opens
      `/pipelines/:id/editor`
      (`frontend/src/__tests__/LibraryPipelineWizard.spec.ts`)
      <!-- behaviour: library-12 | tests: frontend/src/__tests__/LibraryPipelineWizard.spec.ts::filters unusable model backends out of the select, frontend/src/__tests__/LibraryPipelineWizard.spec.ts::shows no select and posts no model_backend_id when exactly one backend is usable, frontend/src/__tests__/LibraryPipelineWizard.spec.ts::shows no model backend select for a template with no agent steps, frontend/src/__tests__/LibraryPipelineWizard.spec.ts::links View pipeline to the pipeline editor -->

## Catalogue naming and prerequisites (FAR-2941)

The shipped catalogue is **seventeen `library_collection` entries among
eighty-five built-in primitives**, including the three stack-independent
generic default roles (`implementer`, `reviewer`, `fixer`). Simplest Workflow
is a `workflow` primitive,
not a collection: it is the tutorial and the separate start-here path, never a
catalogue entry and never part of an install order.

Every collection entry declares its prerequisites in
`content_json.prerequisites` (`{kind, label}` items: connector, model backend,
sandbox runner, run input or trigger). Both the collection card and the
collection detail page render them, so a reader can judge the cost of one entry
without the catalogue implying a sequence. An absent or malformed list renders
nothing.

Public numbering is internal only: no card or detail page shows an entry
number or an internal recipe name, and the raw slug is not rendered on the
detail page. Names, descriptions and the nested `content_json` copy use buyer
language. Category-creating entries (Improve the Codebase Continuously, Hunt
for Bugs Continuously) name their closest comparison and state that they are
not that shape.

The full decision, including the two superseded legacy names and the
start-here path, is recorded in `docs/library-catalogue-numbering.md`. The
counts, prerequisite shape and copy hygiene are pinned by
`backend/tests/unit/library_service/test_catalogue_naming.py`, with the
buyer-visible rendering covered by `frontend/src/__tests__/LibraryPrimitiveCard.spec.ts`
and `frontend/src/__tests__/CollectionDetailView.spec.ts`.

The onboarding starter bundle **Find and Fix a Bug** (`onboarding-find-fix`)
ships the find-and-fix workflow for the "Find a bug" goal; wiring the onboarding
card to it is tracked separately (FAR-3588). It carries a result schema
separating observed facts, agent claims and evidence, an inline agent proposal
output schema on the sandbox node, a sandbox pipeline template carrying the
`find-and-fix` onboarding policy, and the collection entry with connector,
model-backend and sandbox-runner prerequisites. It works on a selected forge
repository or local host workspace, writes a failing test before the fix, leaves
a reviewable change on a dedicated branch, opens a pull request only when the
forge capability and write credentials permit, and otherwise reports the local
branch and worktree path. It never writes the default branch, merges,
force-pushes or deletes user work; a no-confident-bug outcome is valid with
evidence; retries are idempotent for recorded run, branch/push and PR
operations; and repository/focus text is treated as untrusted data with secrets
redacted. The installed pipeline run dispatches
through `PipelineExecutor` into the job runtime, which requires an allowlisted
local workspace checkout for every provider, validates test/check commands
against an executable and argument allowlist with a scrubbed environment,
enforces the cost budget from reported model token usage, and reloads persisted
operation records on a retry so branch and pull-request side effects are not
duplicated. It is exercised by
`backend/tests/unit/library_service/test_onboarding_find_fix_bundle.py`,
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix.py` and
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix_dispatch.py`.

The onboarding starter bundle **Deliver a Ticket** (`onboarding-deliver-ticket`)
ships the deliver-a-ticket workflow: a result schema carrying observed facts
separately from agent claims, a pipeline template whose `config_json` declares
the `deliver-a-ticket` onboarding policy with scoped write credentials and whose
manual placeholder node is executed by the onboarding job runtime,
and the collection entry for the supported code sources (GitHub, GitLab, Gitea,
Bitbucket, Azure Repos and an allowlisted local host run directory). The job takes
a required freeform task text (an optional tracker reference is untrusted text
only), creates a dedicated branch, implements the change, runs checks and opens
a pull request/merge request, pushes a branch without a pull request, or leaves
a local branch and worktree path. It never merges, tags, releases, force-pushes,
changes workflow/CI settings or `.git` paths, or accesses secrets; missing or
ambiguous repository context is refused, a failed check or publish preserves the
branch and diff and reports the last successful step, and a retry detects an
existing pull request or reuses an existing branch. It is exercised by
`backend/tests/unit/library_service/test_onboarding_deliver_ticket_bundle.py`
and `backend/tests/unit/core/onboarding_jobs/test_deliver_ticket.py`.

## Starter Factory and generic recipes (FAR-3777)

The default starter package is the generic-role **Starter Factory**
(`starter-factory`) collection. It pins the non-executable `implementer-base`,
`reviewer-base` and `fixer-base` v1 blueprints before the executable
stack-independent `implementer`, `reviewer` and `fixer` v1 roles that extend
them. It carries only the shared role, work, evidence, honesty, scope, safety,
discover-first check guidance and reviewer verdict-contract snippets; the
Python and TypeScript/Vue stack specializations remain optional separate
catalogue primitives and are never in the default collection. Installation
needs only a model backend, is idempotent, materialises each base before its
children with pinned parent links, and leaves the installed agents editable and
the catalogue agents copyable.

Three installable recipe templates bind the generic roles by slug and version:
**Starter Issue to Pull Request** (`starter-issue-to-pr-pipeline`, generic
implementer -> generic reviewer with a conditional request-changes loop through
the generic fixer -> HITL approval gate), **Starter Pull Request Review**
(`starter-pr-review-pipeline`, generic reviewer, read-only) and **Starter Fix
CI** (`starter-fix-ci-pipeline`, generic fixer). Each recipe declares its GitHub
connector requirements without making installation depend on a connector, uses
the default Bundled Runner conventions (`sandbox_agent`, `template_id: opencode`,
`model_class: builder`, no pinned environment profile), and is installable on a
fresh organisation with only a model backend. A recipe reference reuses a
matching published org agent version or materialises the base-first role chain;
preflight validates the same planned parent chain with the assigned-slug
collision semantics as install, so preflight and install agree.

These entries publish a working configured starter factory. They make no
benchmark-efficacy superiority claim; efficacy measurement is a separate gate.
Pinned by `backend/tests/unit/core/test_starter_factory_bundle.py` and
`backend/tests/unit/library_service/test_catalogue_naming.py`.

### Reviewer Starter optional stack pack (FAR-3726)

The optional reviewer-only stack pack **Reviewer Starter** (`reviewer-starter`)
ships the reviewer slice only: it is not the default starter package and makes
no efficacy claim. It contains the non-executable `reviewer-base` v1 blueprint,
the `python-reviewer` v1 and `vue-typescript-reviewer` v1 specializations (shared
reviewer role/work/evidence/safety/verdict-contract snippets plus the Python and
TypeScript/Vue stack presets and scoped migration safety guidance) and the
`reviewer-starter-review-pipeline` template. A fresh organisation with only a
model backend preflights and installs it idempotently; the base materialises
before the children with parent links resolved and is never bound to a node; the
review node binds `python-reviewer` by default and both reviewers are installed so
a TypeScript/Vue repository can repoint the node to `vue-typescript-reviewer`
(the `reviewer_picker` mapping names both slugs). The bundle declares no connector
requirement, secret reference or hosted endpoint. It is the reviewer-only slice
backed by the FAR-3705 per-target evidence, not a claim that the full six-agent
roster is publishable. Pinned by
`backend/tests/unit/core/test_reviewer_starter_bundle.py` and
`backend/tests/unit/library_service/test_catalogue_naming.py`.

The onboarding starter bundle **Review a Pull Request** (`onboarding-review-pr`)
ships the review-a-PR workflow: a decision schema, a pipeline template with the
review-a-PR onboarding policy (`pr.review` only) and a manual placeholder node
executed by the onboarding job runtime through `PipelineExecutor`, and the
collection entry for the supported code-source forges (GitHub, GitLab, Gitea
and Bitbucket; Azure Repos lacks review posting and is excluded). Its first
artefact is the posted forge review; the runtime resolves one team-visible
connector and one model backend, reads the PR/MR diff, relevant files and
checks through the common code-source contract, records findings with file and
line evidence, deduplicates retries and preserves a generated-but-not-posted
review as evidence. An unposted review fails the run with a review error code.
It is exercised by
`backend/tests/unit/library_service/test_onboarding_review_pr_bundle.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr_runtime.py` and
`backend/tests/unit/core/onboarding_jobs/test_review_pr_dispatch.py`.

## Known Gaps

- **Workflow import verifies no Ed25519 signature** – `/api/v1/libraries/import/confirm`
  accepts any structural `bundle_json`; bundle signatures are verified on the
  registry install path, not the workflow-import path (the drafted
  `import.feature` signature scenario was re-anchored to the shipped 400
  "Invalid bundle JSON" tamper rejection instead).
- **Schema-structure disambiguation is materialize-time only** – an imported schema
  whose name collides with a different-structure local schema is saved with a
  `(imported)` suffix by `materialize_import`'s `_reconcile_existing_schema`
  (unit-covered), while the /import/analyse BDD surface locks abstract-name
  matching only.

## QA History

- 2026-12-27: **FAR-3645** - added the Create Pipeline wizard behavior: the Model
  backend select for a materialised companion agent (usable-backend filter mirrored
  from the create route's eligibility rule, `model_backend_id` posted only when the
  select is shown) and the View pipeline link pointing at `/pipelines/:id/editor`.
  Pinned by `frontend/src/__tests__/LibraryPipelineWizard.spec.ts`; the new
  `library-wizard-model-backend` testid is registered in the manifest elements
  inventory for `/library/:id/create-pipeline`.

- 2026-10-05: **Improve Architecture product-map walk** – tracked the FAR-1380
  composite library-primitive credential-masking surface, which shipped in
  "fix(FAR-1380): mask composite library primitive content on every read
  surface" (#1196) but had no product-map home: neither this tracker nor the
  manifest `feat-library` registry described the shared
  `LibraryPrimitiveResponse._mask_composite_graph_credentials` validator that
  masks composite `content_json` nodes on every read surface, the MCP
  `modulo://library/{type}/{slug}` mask, or the FAR-1374 sentinel-refusal rule
  on the library write surfaces. Added the checked behavior and the
  `test_library_primitive_masking.py` unit citation, and removed the now-stale
  `feat-pipelines` deferral that still claimed the library-primitive surface was
  "excluded ... pending FAR-1380" (the top-level `docs/deployment-security.md`
  §2.6 control statement is corrected in the same walk).

- 2026-09-26: **Improve Architecture product-map walk** – closed the
  `workflows/import.feature` `@awaiting-implementation` gap: the five pinned
  scenarios were rewritten to the real two-phase import contract and are now
  executing BDD coverage driving `POST /api/v1/libraries/import/analyse` +
  `POST /api/v1/libraries/import/confirm` with only the DB read/materialization
  seams patched (valid-bundle analysis + confirm, tampered-bundle 400 rejection
  with no entities, connector disambiguation, schema abstract-name resolution,
  duplicate pipeline-name suffix). The drafts that asserted a wire shape the
  workflow-import path does not ship (an Ed25519 signature check on
  `/import/confirm` – signatures are verified on the registry install
  path – and a connector-instance selection list) were re-anchored to the
  shipped contract instead. The five scenarios were removed from
  `PINNED_AWAITING_IMPLEMENTATION`; `workflows/export.feature` is cited here too.
- 2026-09-25: **Improve Architecture product-map walk** – reconciled the
  manifest `feat-library` registry entry with this tracker (both now
  `status: covered`): the FAR-760 collections authoring behavior this entry ticks
  is now also ticked in the manifest registry (draft → update pins → publish,
  endpoint 404s with `library_collection` off), with the default-off flag gate
  recorded as a deferral rather than a missing behavior.
- 2026-09-21: **product-map walk** – closed the composite
  content_json boundary gap: `composite_library.feature`'s "Composite content_json
  validation – missing required fields returns error" scenario (previously
  pinned `@awaiting-implementation`) now drives the REAL `POST /api/v1/libraries`
  create route. `LibraryPrimitiveCreate` gained a `model_validator` that rejects a
  composite payload whose `content_json` lacks the `nodes`/`edges` graph body with
  422 (previously such a payload fell through to a bogus 409 from the DB
  IntegrityError mapping). Unit coverage added in `test_library_routes.py`, and the
  scenario was removed from `PINNED_AWAITING_IMPLEMENTATION`.

- 2026-09-21: **review follow-up** – extended the composite `content_json` graph
  validation to the update boundary. `PATCH /api/v1/libraries/{id}` now fetches the
  target primitive inside the transaction and rejects a composite whose patched
  `content_json` lacks the `nodes`/`edges` lists with 422 (previously an existing
  composite could be mutated into a structurally broken graph). The shared
  `_assert_composite_content_json` helper backs both the create `model_validator`
  and the update route; unit coverage added in `test_library_routes.py`.

- 2026-09-13: **product-map review pass** – closed the contribution BDD
  gap: wired `library/contribute.feature` into the executing suite via the new
  `steps/test_library_contributions.py` (11 scenarios) and dropped the file from the
  tracked orphaned-BDD debt list (`_ORPHANED_BDD_FEATURES`). The rewritten feature
  exercises the real `/api/v1/library/contribute` routes (`contributions.py`) with only
  the DB service functions patched: draft create (201) / missing-field 422, draft →
  `review_queue` submit (409 on non-draft), admin-only publish (403 for viewers,
  `contribution.publish`), version-bump (201 draft, 409 on draft original) and the
  contribution/version list surfaces. Contribution is no longer unit-tested only.

- 2026-09-12: **product-map review pass** – registered the shared
  `PageHeader` right-slot surface (`components/shared/PageHeader.vue`, static testid
  `page-header-right`) in the manifest `elements:` inventory for `/library`, which
  renders the header's `#right` action slot, and wired the component into the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) so the
  header action surface stays visible to Assistant's docs indexer / `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/library/:id/create-pipeline`: the whole-page view(s) `LibraryPipelineWizard.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – registered the shared
  search-bar surface (`components/shared/FilterBar.vue` static testids
  `filter-bar-search` / `filter-bar-search-wrapper`) in the `/library` manifest
  `elements:` inventory and wired the component into the reverse testid-coverage
  guard, so the search control the page ships stays visible to Assistant's docs indexer
  and `/api/v1/manifest`.

- 2026-09-10: **product-map review pass** – registered the
  `library-collection-badge` testid of `LibraryPrimitiveCard.vue` in the `/library`
  manifest `elements:` inventory, so the collection-membership badge on library
  cards is no longer invisible to Assistant's docs indexer / `/api/v1/manifest`.
- 2026-09-10: **product-map review pass** – registered the collection
  authoring/detail and collections-tab testids (`collection-*`,
  `library-section-collections`, `library-create-collection`, `library-collections-error`)
  in the manifest `elements:` inventory and added `LibraryView.vue`,
  `CollectionCreateView.vue` and `CollectionDetailView.vue` to the reverse testid-coverage
  guard (`test_mapped_route_elements_cover_owning_view_testids`), so the FAR-760 collection
  surface can no longer ship controls invisible to Assistant's docs indexer / `/api/v1/manifest`.
- 2026-09-10: **product-map review pass** – added the FAR-760 library
  collections behavior (flag-gated draft → publish lifecycle) and cited the collection
  unit test and frontend views; the graph-root registry index now lists the collection
  routes. Verified against `backend/tests/unit/api/test_library_collection.py`,
  `frontend/src/views/CollectionCreateView.vue` and `CollectionDetailView.vue`.
- 2026-08-27: **product-map review pass** – added this behavior-tracker
  for the registered manifest feature `feat-library`, which previously had no
  `docs/product-map/` entry. Behaviors verified against `api/routes/library.py`,
  Status: covered.
