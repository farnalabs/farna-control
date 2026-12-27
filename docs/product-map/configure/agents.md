---
id: feat-agents
prd: N/A
adr: []
code:
  - frontend/src/views/agents
  - frontend/src/components/agents
  - frontend/src/views/AgentEditorView.vue
  - frontend/src/composables/useAgentDisplay.ts
  - frontend/src/router/index.ts
  - frontend/src/config/navigation.ts
  - backend/src/farna/api/routes/agents.py
  - backend/src/farna/api/routes/agent_versions.py
unit-tests:
  - frontend/src/__tests__/agentsNavigationScaffold.spec.ts
  - frontend/src/__tests__/AgentSnippetsView.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/src/__tests__/AgentsManagementViews.spec.ts
  - frontend/src/__tests__/useAgentDisplay.spec.ts
  - frontend/src/__tests__/CommandPalette.spec.ts
  - frontend/tests/e2e/agents-management.spec.ts
  - backend/tests/unit/api/test_farna_agents_api.py
  - backend/tests/unit/api/test_agents_endpoint.py
status: partial
---

# Farna Agents

Agents and Snippets navigation, routes and product-map scaffolding, plus the
FAR-3527 agent management UI part A. `/agents` is the Agents list route in the
CONFIGURATION sidebar group with Agent definitions and Snippets tabs; `/agents/snippets`
hosts the snippet library (folders, tags, search, plain-text source viewer and
editor, delete guard) delivered by FAR-3526, and the agent detail and
version-history routes live under `/agents`. FAR-3527 part A delivers the
management UIs for `/agents`, `/agents/:id` and `/agents/:id/versions`. The four
routes (`/agents`, `/agents/snippets`, `/agents/:id`, `/agents/:id/versions`)
remain `visibility: unreleased` (dev-mode only); `/agents/new` and
`/agents/:id/edit` stay live and keep their live `/pipelines` parent so
cancelling or following the breadcrumb never bounces a normal-mode user to the
Dashboard.

## Behaviors

- [x] Agents list shows name, description, kind badge, harness, current version,
      based-on parent and used-by pipeline count from the agents API metadata;
      search and kind filters apply over loaded rows, Load more pages through the
      remaining agents, the empty state offers Start from and New agent, and
      callers without agent.update see a read-only notice
      (`frontend/src/__tests__/AgentsManagementViews.spec.ts`)
      <!-- behaviour: agents-01 | tests: frontend/src/__tests__/AgentsManagementViews.spec.ts::lists agents with version metadata and filters by search text -->
- [x] Agent detail shows the current published version, status, digest,
      based-on parent, used-by count, harness, resolved prompt preview and
      version-history link; Edit is gated on agent.update and callers without it
      see a read-only explanation (`frontend/src/__tests__/AgentsManagementViews.spec.ts`)
      <!-- behaviour: agents-02 | tests: frontend/src/__tests__/AgentsManagementViews.spec.ts::renders the current version prompt preview and summary on the detail page, frontend/src/__tests__/AgentsManagementViews.spec.ts::shows a read-only explanation on the detail page without agent.update -->
- [x] The create and edit editor exposes basics (name, description, slug, kind
      defaulting to harness), harness and model_class fields, Start from blank,
      existing agent exact published version or seeded library example, exact
      parent-version selection on edit, draft save and a gated Publish action;
      switching Start from mode clears selections and provenance and switching to
      blank resets the form, and a sparse seeded example resets config defaults
      (`frontend/src/__tests__/AgentEditorView.spec.ts`,
      `frontend/tests/e2e/agents-management.spec.ts`)
      <!-- behaviour: agents-03 | tests: frontend/src/__tests__/AgentEditorView.spec.ts::clears source selections and copied fields on mode change and resets the form on blank, frontend/src/__tests__/AgentEditorView.spec.ts::resets config defaults before applying a sparse seeded example, frontend/src/__tests__/AgentEditorView.spec.ts::publishes a harness draft from the editor and announces the digest, frontend/tests/e2e/agents-management.spec.ts::starts from a seeded example and publishes a draft version -->
- [x] Version history lists vN with localized status/source, harness, digest and
      based-on parent version number; Load more pages through remaining versions;
      publishing a draft is gated on agent.publish and announces the version and
      digest or surfaces validation errors (`frontend/src/__tests__/AgentsManagementViews.spec.ts`)
      <!-- behaviour: agents-04 | tests: frontend/src/__tests__/AgentsManagementViews.spec.ts::publishes a draft version and announces the digest, frontend/src/__tests__/AgentsManagementViews.spec.ts::surfaces a publish validation error without showing a success notice, frontend/src/__tests__/AgentsManagementViews.spec.ts::loads further version pages and recovers from a page error -->
- [x] Agent list/detail responses expose current-version metadata (number, status,
      digest, parent version number, harness) and used-by counts from
      non-archived pipelines, and version responses expose parent_version_no
      (`backend/tests/unit/api/test_farna_agents_api.py`,
      `backend/tests/unit/api/test_agents_endpoint.py`)
      <!-- behaviour: agents-05 | tests: backend/tests/unit/api/test_farna_agents_api.py::test_agent_version_parent_version_no_and_agent_metadata, backend/tests/unit/api/test_agents_endpoint.py::test_agent_response_coerces_version_metadata_types -->
- [x] Snippet library list, search, folder navigation, editor and delete flows
      delivered by FAR-3526: folder navigation and creation, debounced search and
      tag chips backed by URL query state with stale-response dropping, escaped
      plain-text source view, create/edit saving a new immutable version only on
      body change, and a delete guard surfacing the server usage conflict
      (`frontend/src/__tests__/AgentSnippetsView.spec.ts`)
      <!-- behaviour: agents-06 | tests: frontend/src/__tests__/AgentSnippetsView.spec.ts::loads snippets and renders source as escaped plain text, frontend/src/__tests__/AgentSnippetsView.spec.ts::debounces search input and ignores a stale response that resolves after a newer one, frontend/src/__tests__/AgentSnippetsView.spec.ts::blocks deletion with the server usage conflict and keeps the snippet -->
- [ ] Pipeline node picker selects an exact published agent version and runner
      profile
      <!-- behaviour: agents-07 | tests: none -->
- [ ] Run detail shows dispatched agent version, resolved digest and runner
      provenance
      <!-- behaviour: agents-08 | tests: none -->
- [ ] Agent management UI part B: inheritance inherited/changed display,
      preview/diff and skills/MCP/secret/permission editors (FAR-3528)
      <!-- behaviour: agents-09 | tests: none -->
## Known Gaps

- Agent management UI part B (inheritance inherited/changed display, preview/diff
  and skills/MCP/secret/permission editors) is delivered by FAR-3528.
- Pipeline node picker pinned-version selection and run-detail provenance are not
  part of the management UI slices.
