---
id: feat-assistant
prd: 8.23
adr:
  - ADR 007 (Assistant UI commands)
  - ADR 011 (Assistant context sources)
  - ADR 014 (Assistant MCP API key JWT)
code:
  - backend/src/farna/api/routes/assistant.py
  - backend/src/farna/api/routes/admin_assistant.py
  - backend/src/farna/core/assistant
unit-tests:
  - backend/tests/unit/api/test_me_assistant_skills.py
  - backend/tests/unit/api/test_assistant_routes.py
  - backend/tests/unit/api/test_admin_assistant_routes.py
  - backend/tests/unit/api/test_assistant_role_gate.py
bdd:
  - backend/tests/bdd/features/assistant
depends-on:
  - feat-model-backends
status: partial
---

# Assistant Configuration & Skills

Assistant is the in-app AI assistant (PRD §8.23). The user-facing surface
(`/api/v1/assistant/sessions*`, `/assistant`) provides persistent multi-turn sessions with SSE
streaming and message CRUD. System-wide capability policy selects one of four additive tiers:
`disabled`, `chat_only`, `ui_read`, or `full`. `chat_only` permits conversation only; `ui_read` additionally permits page-context reading;
`full` additionally permits MCP tool execution and edits. The server enforces these
capabilities for chat access, page-context inclusion, MCP tool exposure, and tool execution.
Navigation and browser-driving tools (including navigate, go_back, get_url, get_manifest,
click, fill, select, press, extract, and wait) remain unavailable at every tier, and calls for
removed tools fail with an SSE `event: error` frame on the HTTP 200 stream instead of
executing.
The `/assistant` page is a single-conversation chat surface with the chat body, message input
and a New conversation action only: no session tabs, history drawer, skills or context-source
management UI, and the shared chat component offers no slash-command menu in assistant-only
mode. The route carries `feature_flag: assistant` (a disabled flag redirects to the locked
page) and `visibility: unreleased` (dev mode required). The page also runs a fail-closed access
check before it renders or requests any session: the `runner` org role, a loaded plan whose
assistant feature flag and dev-mode visibility hold, and the capability endpoint's chat
capability. It waits on a loading state until the plan and capability checks settle (both
bounded by a timeout); a failed or malformed check shows the unavailable state with a Try
again action, and a policy refusal shows the unavailable state naming the cause, with no chat
input, New conversation control or session request. The backend remains the enforcement point
for every capability. The admin surface
(`/api/v1/admin/assistant`, `/admin/assistant`, `/settings/assistant`) manages org-level
assistant config (provider, model, system prompt, access list, and optional organisation-scoped
`model_backend_id`),
reusable org/user skills, and context sources. System administrators select the system-wide
capability tier on the Features page. Using the assistant needs the `runner` org role or
higher. The admin page also records an access list (users, teams, org roles). That list is
saved but is not consulted by any assistant route, so it does not grant or restrict access.
The Alpha hard-disable remains active: the effective tier is `disabled`, the default is off,
and organisation overrides or licence entitlements cannot enable the assistant. A future
release must deliberately lift the hard-disable before a non-disabled tier can take effect.

Page context is a typed, versioned (`schema_version: 1`) wire payload attached to every
product chat message sent to `POST /api/v1/assistant/sessions/{id}/stream`. The separate
`POST /api/v1/assistant/sessions/{id}/messages` endpoint is storage-only (it persists a
transcript row and never runs a model turn); `page_context` is not part of that request.
The stream payload carries route, route params, referenced entities plus bounded visible
page state (`browser_observed`), user-typed draft values (`user_typed`) and dirty metadata
(`user_typed` values that differ from the last-sent baseline, compared with persisted state
by the backend). Frontend `usePageContextCollector.ts` captures this at send time from the
live rendered DOM: by default it collects visible `h1`-`h3` headings and editable text-like
inputs, textareas and selects, and merges an explicit registry plus opt-in
`data-assistant-context="visible"` / `"draft"` and `data-assistant-field` elements. Hidden,
`aria-hidden`, `display:none`/`visibility:hidden`, password/hidden/checkbox/radio/file
controls, password/OTP/card autocomplete tokens, secret-named/labelled fields, masked values
and regions under `data-assistant-context="off"`, `data-sensitive` or `data-assistant-ignore`
are not collected. Route-derived entities map the real router routes: `pipeline-editor`
(`id`) to `pipeline:<id>` and `run-detail` / `run-agent-activity` (`id`) to `run:<id>`; other
pages carry no route-derived entity, and registered/DOM `data-assistant-entity` values are
merged into `entities` (the Settings teams rename form is wired as `team:<id>` / `name`).
Dirty baselines are keyed by `(entity, field)`, reset on route change and session change, and
registrations are cleared/scoped on navigation. Sensitive filtering runs on raw values before
truncation on both sides: normalised field-name terms include pass/password/passwd/pwd/pin/
passcode, secret, token, api-key/access-key/signing-key/encryption-key/private-key,
credential, authorization, cookie, session, otp/one-time, mfa, bearer, card number, cvv/cvc,
ssn, iban, oauth and jwt; values containing masked bullets/stars, bearer/basic tokens,
`sk-`/`sk_live_`/`AKIA`/`xoxb-`/`gho_`/`ghs_`/`ghp_`/`github_pat_`/`glpat-`/`AIza`/`eyJ`
tokens or `secret=`/`token=` query assignments are dropped; route, params and entities use
the same predicates. Control characters, newlines, U+2028 and U+2029 are rejected by the
backend in every client-controlled string; values are JSON-quoted in the prompt with
entity/field targets quoted too, and typed values preserve spaces while control characters
are normalised to spaces. Limits are 200-char route, 20 params (64-char keys, 256-char
values), 20 entities (120 chars), 30 entries per visible/typed/dirty list (120-char field
names, 500-char values) and 16 KiB serialized covering the whole object; the client shrinks
visible then typed lists, params, entities and route before dropping dirty entries as a last
resort, always setting `truncated` when it trims, and the server rejects invalid or oversized
payloads with 422. The UI-read capability (`ui_read`) gates page context on both sides: a
shared Pinia capability state resolves once before the first stream so a `ui_read` user's
first message carries context and a below-`ui_read` user's collector never reads the DOM;
collection failures fail open with a log and omit `page_context`, and backend
`page_context.py` ignores the payload without reading any backend state below `ui_read`.
At `ui_read` and above the backend checks the effective `page_context` context-source mode
once and computes deltas/reads only when it is `always_on`; it reads referenced
pipeline/run/team entities through existing CRUD reads bounded to five entities (each read
isolated in a savepoint, team reads organisation-filtered, RLS user context set alongside
org context), reports changed fields with both `user_typed` and `backend_persisted` values,
unchanged fields or unavailable with a reason, and renders the changed/dirty delta before
bounded visible and typed summaries into the `## Page Context` prompt section with explicit
untrusted-data framing. The prompt budget reserves and shrinks the backend delta before
optional browser summaries so the delta cannot be truncated away. The `page_context`
context-source mode (`always_on`, `tool`, `off`) decides whether the section is injected.


## Behaviors

- [x] Sessions: `GET/POST /api/v1/assistant/sessions`, `GET/PATCH/DELETE
      /api/v1/assistant/sessions/{id}` – create, rename, list and delete sessions; delete
      removes the session and its messages
      <!-- behaviour: assistant-01 | tests: none -->
- [x] Messages: `GET /api/v1/assistant/sessions/{id}/messages` lists paginated messages and
      `POST` appends a user message
      <!-- behaviour: assistant-02 | tests: none -->
- [x] Streaming: `POST /api/v1/assistant/sessions/{id}/stream` returns an SSE stream of the
      LLM response for the session history
      <!-- behaviour: assistant-03 | tests: none -->
- [x] Capability enforcement: the server applies the selected tier to assistant access and
      stream behaviour. Below `chat_only`, assistant chat routes are denied; below `ui_read`,
      page context is omitted and MCP tools are not advertised; below `full`, MCP tool calls are
      denied without execution. Navigation and browser-driving tools (such as `get_manifest`
      or `click`) remain unavailable at every tier and fail fast with an SSE `event: error`
      frame on the HTTP 200 stream instead of executing
      <!-- behaviour: assistant-04 | tests: backend/tests/unit/api/test_assistant_routes.py::test_stream_tool_events_rejects_get_manifest_tool_call, backend/tests/unit/api/test_assistant_routes.py::test_stream_tool_events_rejects_ui_driving_tool_call, backend/tests/unit/api/test_assistant_routes.py::test_get_all_tool_definitions_returns_only_mcp_tools, backend/tests/unit/api/test_assistant_feature_gate.py::test_capability_chat_gate_denies_with_feature_required_when_tier_disabled, backend/tests/unit/api/test_assistant_feature_gate.py::test_build_stream_tools_param_below_ui_read_omits_navigation_and_mcp, backend/tests/unit/api/test_assistant_feature_gate.py::test_build_stream_system_prompt_ignores_page_context_below_ui_read, backend/tests/unit/api/test_assistant_feature_gate.py::test_stream_tool_events_denies_navigation_and_mcp_below_tiers -->
- [x] Admin config: `GET/PUT /api/v1/admin/assistant/config` reads and updates the
      assistant's provider/model/prompt/access settings, including the optional organisation-scoped
      `model_backend_id`; `GET /available-providers` lists selectable providers
      <!-- behaviour: assistant-05 | tests: backend/tests/unit/api/test_admin_assistant_routes.py::test_update_config_persists_valid_model_backend_id, backend/tests/unit/api/test_admin_assistant_routes.py::test_update_config_rejects_model_backend_from_another_org -->
- [x] System-wide capability policy: `GET/PUT
      /api/v1/admin/feature-flags/assistant-capability` exposes the four tiers
      (`disabled`, `chat_only`, `ui_read`, `full`) and their derived capabilities. A system
      administrator controls the tier from the Features page; the stored policy defaults to
      `disabled`, and the Alpha hard-disable forces the effective tier to `disabled` and
      rejects attempts to select a non-disabled tier until a future release deliberately
      lifts that hard-disable. Organisation feature overrides and licence entitlements do
      not enable the assistant
      <!-- behaviour: assistant-13 | tests: backend/tests/unit/api/test_admin_feature_flags.py::test_get_returns_stored_effective_hard_disabled_and_catalogue, backend/tests/unit/api/test_admin_feature_flags.py::test_get_defaults_to_disabled_when_no_policy_stored, backend/tests/unit/api/test_admin_feature_flags.py::test_put_rejects_non_disabled_tier_while_hard_disabled, backend/tests/unit/api/test_admin_feature_flags.py::test_put_allows_tier_after_hard_disable_lifted, backend/tests/unit/api/test_admin_feature_flags.py::test_get_requires_system_admin, backend/tests/unit/api/test_assistant_feature_gate.py::test_org_override_does_not_enable_the_assistant, frontend/src/__tests__/AdminFeaturesView.spec.ts::shows the assistant access card with tiers and a hard-disabled note for system admins, frontend/src/__tests__/AdminFeaturesView.spec.ts::saves the chosen capability tier and applies the response -->
- [x] Capability endpoint: authenticated clients can call `GET
      /api/v1/me/assistant/capabilities` even when the assistant is disabled. It returns the
      effective tier, capability list, and `ui_read` / `edits` booleans for client gating
      <!-- behaviour: assistant-14 | tests: backend/tests/unit/api/test_assistant_feature_gate.py::test_capabilities_endpoint_is_reachable_when_the_assistant_is_disabled, backend/tests/unit/api/test_assistant_feature_gate.py::test_capabilities_endpoint_reports_the_reported_tier -->
- [x] Admin skills CRUD (`GET/POST /api/v1/admin/assistant/skills`,
      `PUT/DELETE /api/v1/admin/assistant/skills/{skill_id}`): org-level
      reusable skills named `org:...`. Users manage their OWN skills through
      `GET/POST /api/v1/me/assistant/skills` and
      `PUT/DELETE /api/v1/me/assistant/skills/{skill_id}`
      (`UserAssistantSkillsView.vue`, `test_me_assistant_skills.py`); skills
      inject instructions into the assistant context (ADR 011)
      <!-- behaviour: assistant-06 | tests: backend/tests/unit/api/test_me_assistant_skills.py -->
- [x] Context sources: `GET/PUT /context-sources/{key}` and `DELETE /context-sources`
      manage the extra context injected into the assistant window
      <!-- behaviour: assistant-07 | tests: none -->
- [x] Access list: the admin config stores user ids, team ids and org roles. `viewer`
      is not a grantable role and is dropped on load and save. The list is not enforced:
      no route calls `AssistantConfigService.check_access`, whose matching rules alone
      are covered by `assistant_access_control.feature`
      <!-- behaviour: assistant-08 | tests: backend/tests/bdd/features/assistant/assistant_access_control.feature, backend/tests/unit/api/test_assistant_role_gate.py::test_viewer_cannot_be_granted_on_the_assistant_access_list, backend/tests/unit/api/test_assistant_role_gate.py::test_stored_viewer_access_entry_loads_without_being_presented -->
- [x] The UI-driving configuration surface was removed with FAR-2232: the org
      assistant config (`AssistantConfig` in `core/assistant/config_service.py`)
      carries no `tool_permissions` / `permission_mode` / `allowed_page_patterns` /
      `allowed_selectors` / `nogo_*` / `auto_execute_threshold` / rate-limit fields,
      the `/admin/assistant` page renders no Tool Permissions or Safety & Limits
      panel, migration `0340_drop_assistant_ui_driving_flag_row` deletes the leftover
      `assistant_ui_driving` feature-flag catalog row, and the obsolete `en-US` i18n
      keys are swept
      <!-- behaviour: assistant-09 | tests: none -->
- [x] Guidance tuning ships end to end: `additional_guidance` is a first-class field on
      the admin assistant config (`GET/PUT /api/v1/admin/assistant/config`, model in
      `core/assistant/config_service.py`), edited through the Additional Guidance
      textarea in the admin settings view and asserted on the PUT body
      (`AdminAssistantView.spec.ts`)
      <!-- behaviour: assistant-10 | tests: none -->
- [x] BDD coverage across sessions, messages, context window, context sources, skills,
      admin config, UI commands and access control (`backend/tests/bdd/features/assistant/`)
      <!-- behaviour: assistant-11 | tests: none -->
- [x] Using the assistant needs the `runner` role or higher (`assistant.use`): creating,
      renaming and deleting chat sessions, appending messages, streaming a reply, and
      changing personal skills or personal context sources are refused with 403 for a
      `viewer`, including the read-only demo user. Reads stay open to viewers. The routes
      accept a signed-in user token only, and the organization authorization-enforcement
      switch applies to this gate as to other role gates. The UI offers a viewer no
      assistant panel, launcher or Analyze button, shows `/assistant` as needing the
      runner role, and shows `/settings/assistant` read-only
      <!-- behaviour: assistant-12 | tests: backend/tests/unit/api/test_assistant_role_gate.py::test_viewer_cannot_use_the_assistant, backend/tests/unit/api/test_assistant_role_gate.py::test_runner_and_above_can_use_the_assistant, backend/tests/unit/api/test_assistant_role_gate.py::test_viewer_can_still_read, frontend/src/__tests__/assistant-role-gates.spec.ts::tells a viewer the runner role is needed and makes no assistant requests -->
- [x] Page context is a typed, bounded, versioned wire payload (`schema_version: 1`) attached to
      every product chat message sent through
      `POST /api/v1/assistant/sessions/{id}/stream` (the messages POST is storage-only and
      accepts no page_context): route, real-router-derived params/entities, browser-observed
      visible state from rendered headings, user-typed drafts from safe form controls and dirty
      metadata keyed by `(entity, field)`, captured at send time from the live DOM with default
      safe collection plus explicit registry/opt-in attributes, sensitive fields/values
      excluded before truncation, hidden/sensitive controls skipped, and the whole 16 KiB
      payload bounded client-side. A shared capability state resolves once before the first
      stream; below `ui_read` the collector never reads the DOM and the backend ignores the
      payload, while `always_on` context-source mode is checked before any delta reads. The
      server validates all client strings (control chars rejected), isolates each entity read
      in a savepoint, org-scopes team reads with RLS user context, compares dirty fields
      against persisted pipeline/run/team state bounded to five entities, preserves the
      backend-computed delta ahead of budget-trimmed browser summaries, and renders
      per-field provenance (`browser_observed`, `user_typed`, `backend_persisted`), unavailable
      reasons and untrusted-data framing.
      <!-- behaviour: assistant-15 | tests: backend/tests/unit/assistant/test_page_context.py::test_fixture_payload_validates, backend/tests/unit/assistant/test_page_context.py::test_gate_ignores_page_context_below_ui_read_without_reads, backend/tests/unit/assistant/test_page_context.py::test_changed_dirty_field_reports_both_provenances, backend/tests/unit/assistant/test_page_context.py::test_backend_delta_survives_large_visible_and_typed_summaries, backend/tests/unit/assistant/test_page_context.py::test_db_read_failure_is_isolated_by_savepoint_and_outer_transaction_stays_usable, backend/tests/unit/api/test_assistant_routes.py::test_stream_accepts_frontend_shaped_page_context_payload, backend/tests/unit/api/test_assistant_feature_gate.py::test_build_stream_system_prompt_ignores_page_context_below_ui_read, frontend/src/__tests__/assistantPageContextContract.spec.ts::collector output validates against the generated schema and matches the shared fixture, frontend/src/__tests__/usePageContextCollector.spec.ts::collects safe default visible headings and form values from the rendered DOM, frontend/src/__tests__/useAssistantStream.spec.ts::captures fresh page context for every message and tracks dirty changes since the last send, frontend/src/__tests__/assistantPageContextProduction.spec.ts::collects visible headings and the typed dirty team rename value from SettingsTeamsView -->


## Known Gaps
- **Page-context persisted delta only resolves pipeline, run and team entities**: route
  mapping covers `pipeline-editor` and the run routes, and the Settings teams rename form
  supplies `team:<id>`; environment profiles, lifecycle maps, schemas and other resources on
  the page still supply browser-observed/typed values but their dirty fields are reported as
  unsupported entities rather than compared against persisted state.
- **No PRD section reference for the plugin/registry-adjacent assistant tool surface**: the
  MCP API-key/JWT binding is tracked under `feat-mcp` (ADR 014), not here.
- **Test breadth**: the user-session streaming/SSE surface is BDD-covered at the
  feature-file level; the API-level unit coverage is split across
  `test_assistant_routes.py` (session/message CRUD, the SSE stream loop, and the
  tool surface – `_stream_tool_events` rejecting removed navigation and UI-driving
  calls, `_get_all_tool_definitions` returning only MCP tools),
  `test_assistant_exclude_navigation_tools.py` (removed navigation and UI-driving
  tools are never advertised and fail fast), and `test_admin_assistant_routes.py`
  (the admin config/skills surface); `test_me_assistant_skills.py` covers the
  user-facing skills list/create path.
- **Legacy assistant QoL components retained unmounted**: `AssistantSessionDrawer.vue`,
  `AssistantSkillManager.vue`, `AssistantContextSources.vue` and
  `useAssistantTabsStore.ts` are no longer referenced by any production view, and the
  `/assistant` manifest element inventory confirms the simplified surface has no skills,
  history drawer or context-source UI. They remain in the tree with their existing specs
  pending a separate cleanup change so FAR-3440 does not delete their test coverage.

## QA History
- 2026-09-28: **Improve Architecture product-map walk**: reconciled the stale
  "Test breadth" known gap and the under-cited unit coverage. The tracker cited
  only `test_me_assistant_skills.py` while claiming deeper permission-round-trip
  coverage lived there, but the permission helpers
  (`_default_tool_permission`, `_resolve_tool_permission`, `_check_nogo`,
  `_tool_allowlist_disabled`, `_build_permission_request_payload` /
  `_merge_ui_command_results`, `_classify_ui_tool_permissions`,
  `clear_session_approvals_for_account`) and the SSE
  stream/permission-response/reset routes are unit-covered in
  `test_assistant_routes.py`, with the admin config surface in
  `test_admin_assistant_routes.py`. Added both files to `unit-tests:` and
  re-worded the gap to name the actual distribution.
- 2026-09-26: **Improve Architecture product-map walk**: closed `feat-assistant`'s
  stale "auto-execute thresholds and guidance tuning are partially wired" gap. Both
  surfaces ship end to end: `auto_execute_threshold` (AssistantConfig default 0.8)
  is enforced in `_default_tool_permission` (`api/routes/assistant.py`) – a
  `full_auto` action below the threshold is demoted to `requires_approval` – and is
  read/written by the `/admin/assistant` safety panel; `additional_guidance` is a
  first-class `GET/PUT /api/v1/admin/assistant/config` field edited from the
  Additional Guidance textarea. The manifest registry entry is now `status: covered`
  with both behaviors ticked.
- 2026-09-12: **product-map review pass**: registered the shared
  `AnalyticsChart` surface (`components/analytics/AnalyticsChart.vue` static testids
  `analytics-chart` / `analytics-chart-canvas` / `analytics-chart-empty`) in the
  manifest `elements:` inventory for `/assistant`: `AssistantChat.vue` renders
  `<AnalyticsChart>` for analytics-chart conversation turns, so the chart shipped
  in the DOM while staying invisible to Assistant's docs indexer / `/api/v1/manifest`.
  The component is now part of the route's reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`).

- 2026-09-12: **product-map review pass**: registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/admin/assistant`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass**: extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/settings/assistant`: the whole-page view(s) `UserAssistantSkillsView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-11: **product-map review pass**: registered the
  Assistant chat surface on the `/assistant` manifest `elements:` inventory: the page
  already documented its `AssistantOnlyView.vue` chrome (`assistant-only-*`) but not the
  `assistant-analytics-card` static testid its embedded chat panel
  (`components/assistant/AssistantChat.vue`) ships. `test_mapped_route_elements_cover_owning_view_testids`
  now maps `/assistant` to `AssistantOnlyView.vue` + `AssistantChat.vue` so the chat surface
  cannot drift invisible to Assistant's docs indexer / `/api/v1/manifest`.
- 2026-08-28: **product-map review pass**: added this behavior-tracker
  for the registered manifest feature `feat-assistant`, which previously had no
  `docs/product-map/` entry. Behaviors verified against `api/routes/assistant.py`,
  `api/routes/admin_assistant.py`, `core/assistant/*` and the `backend/tests/bdd/features/assistant/`
  suite. Status: covered.
