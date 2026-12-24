---
id: feat-agents
prd: N/A
adr: []
code:
  - frontend/src/views/agents
  - frontend/src/components/agents
  - frontend/src/views/AgentEditorView.vue
  - frontend/src/views/PipelineEditorView.vue
  - frontend/src/components/pipeline/NodeAgentVersionSection.vue
  - frontend/src/components/pipeline/NodeRunnerSection.vue
  - frontend/src/components/pipeline/nodeAgentVersion.ts
  - frontend/src/components/pipeline/useNodeAgentVersions.ts
  - frontend/src/composables/useAgentDisplay.ts
  - frontend/src/router/index.ts
  - frontend/src/config/navigation.ts
  - backend/src/farna/api/routes/agents.py
  - backend/src/farna/api/routes/agent_versions.py
unit-tests:
  - frontend/src/__tests__/agentsNavigationScaffold.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/src/__tests__/AgentsManagementViews.spec.ts
  - frontend/src/__tests__/useAgentDisplay.spec.ts
  - frontend/src/__tests__/CommandPalette.spec.ts
  - frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts
  - frontend/tests/e2e/agents-management.spec.ts
  - frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts
  - backend/tests/unit/api/test_farna_agents_api.py
  - backend/tests/unit/api/test_agents_endpoint.py
status: partial
---

# Farna Agents

Agents and Snippets navigation, routes and product-map scaffolding, plus the
FAR-3527 agent management UI part A. `/agents` is the Agents list route in the
CONFIGURATION sidebar group with Agents and Snippets tabs; `/agents/snippets`
hosts the snippet library, and the existing agent create and edit routes are
re-parented under `/agents` alongside the agent detail and version-history
routes.

## Behaviors

- [x] Agents list shows name, description, kind badge, harness, current version,
      based-on parent and used-by pipeline count from the agents API metadata;
      search and kind filters apply over loaded rows, Load more pages through the
      remaining agents, the empty state offers Start from and New agent, and
      callers without agent.create see a read-only notice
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
- [ ] Snippet library list, search, folder navigation, editor and delete flows
      (FAR-3526)
      <!-- behaviour: agents-06 | tests: none -->
- [x] The pipeline editor's sandbox_agent inspector selects an agent and pins
      one exact published version UUID for save (bound non-published legacy pins remain visible as disabled unavailable options), shows the agent-on-runner summary beside
      the existing runner selector/effective runner/source, keeps legacy inline
      prompt/commands when no version is pinned, blocks saving a newly chosen
      agent until an exact version is pinned (or the explicit legacy
      no-pinned-version option is chosen), and displays server-owned validation for kind,
      published state, harness/capability, model-class resolution and
      environment-profile failures without client-fabricated mismatch badges
      (`frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts`,
      `frontend/src/components/pipeline/NodeAgentVersionSection.spec.ts`,
      `frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts`)
      <!-- behaviour: agents-07 | tests: frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::pins an exact agent version on save and shows the agent-on-runner summary, frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::blocks saving a chosen agent without an exact version and names the node, frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::shows a server agent-version save refusal next to the node, frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts::pins an exact version and saves it on the pipeline graph -->
- [ ] Run detail shows dispatched agent version, resolved digest and runner
      provenance
      <!-- behaviour: agents-08 | tests: none -->
- [ ] Agent management UI part B: inheritance inherited/changed display,
      preview/diff and skills/MCP/secret/permission editors (FAR-3528)
      <!-- behaviour: agents-09 | tests: none -->

## Known Gaps

- Snippet library list, search, folder navigation, editor and delete flows are
  delivered by FAR-3526.
- Agent management UI part B (inheritance inherited/changed display, preview/diff
  and skills/MCP/secret/permission editors) is delivered by FAR-3528.
- Run-detail provenance is not part of the management UI slices.
