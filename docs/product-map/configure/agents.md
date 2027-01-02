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
  - frontend/src/composables/useAgentInheritance.ts
  - frontend/src/composables/useAgentResources.ts
  - frontend/src/router/index.ts
  - frontend/src/config/navigation.ts
  - frontend/src/components/runs/RunAgentProvenance.vue
  - frontend/src/views/RunDetailView.vue
  - backend/src/farna/api/routes/agents.py
  - backend/src/farna/api/routes/agent_versions.py
  - backend/src/farna/db/models/agent.py
  - backend/src/farna/db/models/snippet.py
  - backend/src/farna/db/migrations/versions/0423_definition_workspace_scope_remainder.py
  - backend/src/farna/api/routes/runs.py
unit-tests:
  - frontend/src/__tests__/agentsNavigationScaffold.spec.ts
  - frontend/src/__tests__/AgentSnippetsView.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/src/__tests__/AgentEditorResources.spec.ts
  - frontend/src/__tests__/AgentsManagementViews.spec.ts
  - frontend/src/__tests__/agentResourceEditors.spec.ts
  - frontend/src/__tests__/useAgentDisplay.spec.ts
  - frontend/src/__tests__/useAgentInheritance.spec.ts
  - frontend/src/__tests__/RunAgentProvenance.spec.ts
  - frontend/src/__tests__/RunDetailAgentProvenance.spec.ts
  - frontend/src/__tests__/CommandPalette.spec.ts
  - frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts
  - frontend/tests/e2e/agents-management.spec.ts
  - frontend/tests/e2e/run-detail-agent-provenance.spec.ts
  - frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts
  - backend/tests/unit/api/test_farna_agents_api.py
  - backend/tests/unit/api/test_agents_endpoint.py
  - backend/tests/unit/api/test_runs_agent_provenance.py
status: covered
---

# Farna Agents

Agents and Snippets navigation, routes and product-map scaffolding, the
FAR-3527 agent management UI part A and the FAR-3528 inheritance, preview and
resource editors. `/agents` is the Agents list route in the CONFIGURATION
sidebar group with Agents and Snippets tabs; `/agents/snippets` hosts the
snippet library, and the agent detail and version-history routes live under
`/agents`, while the existing agent create and edit routes stay live and keep
their live `/pipelines` parent so cancelling or following the breadcrumb never
bounces a normal-mode user to the Dashboard. FAR-3527 part A delivers the
management UIs for `/agents`, `/agents/:id` and `/agents/:id/versions`, while
FAR-3526 delivers the `/agents/snippets` snippet library (folders, tags, search,
plain-text source viewer and editor, delete guard). FAR-3530 delivers the
dispatched agent pin provenance on the run detail page: the pinned agent version,
resolved and bundle digests, harness, model, effective runner environment profile
and the separate derived, observed and agent-reported blocks. The four routes
(`/agents`, `/agents/snippets`, `/agents/:id`, `/agents/:id/versions`) remain
`visibility: unreleased` (dev-mode only); `/agents/new` and `/agents/:id/edit`
stay live.

## Behaviors

- [x] Snippets are workspace-scoped: create requires an open `workspace_id` (missing gives 422 `workspace_required`), list accepts an optional `workspace_id` filter, and snippet responses carry `workspace_id`, `visibility` and `owner_team_id` (`backend/src/farna/api/routes/snippets.py`, `backend/src/farna/db/migrations/versions/0423_definition_workspace_scope_remainder.py`)
      <!-- behaviour: agents-15 | tests: backend/tests/unit/api/test_farna_agents_api.py::test_create_snippet_requires_workspace_id, backend/tests/unit/api/test_farna_agents_api.py::test_snippet_workspace_filter_and_response -->
- [x] Snippet folders are workspace-scoped: folder create requires an explicit open `workspace_id` (missing gives 422 `workspace_required`), list accepts an optional `workspace_id` filter, responses carry `workspace_id`, a folder parent must live in the same workspace and organisation, a snippet assigned to a folder must share that folder's workspace, and live folder-name uniqueness is keyed on `(organisation_id, workspace_id, parent, lower(name))` so the same folder name is allowed in two workspaces of one organisation while still refused within one workspace (`backend/src/farna/api/routes/snippet_folders.py`, `backend/src/farna/db/models/snippet.py`, `backend/src/farna/db/migrations/versions/0423_definition_workspace_scope_remainder.py`)
      <!-- behaviour: agents-16 | tests: backend/tests/unit/db/test_farna_agent_schema.py::test_snippet_folder_name_uniqueness_is_scoped_to_a_workspace, backend/tests/unit/api/test_farna_agents_api.py::test_create_snippet_folder_requires_workspace_id, backend/tests/unit/api/test_farna_agents_api.py::test_snippet_folder_workspace_filter_and_cross_workspace_guard, backend/tests/unit/db/test_farna_agent_services.py::test_snippet_folder_workspace_guards, backend/tests/unit/mcp/test_farna_agents_tools.py::test_snippet_tools_end_to_end -->
- [x] Agent definitions are workspace-scoped: create requires an open `workspace_id` (missing gives 422 `workspace_required`), list accepts an optional `workspace_id` filter, and agent responses carry `workspace_id` (`backend/src/farna/api/routes/agents.py`, `backend/src/farna/db/migrations/versions/0423_definition_workspace_scope_remainder.py`)
      <!-- behaviour: agents-14 | tests: backend/tests/unit/api/test_agents_endpoint.py::test_create_agent_requires_workspace_id, backend/tests/unit/api/test_agents_endpoint.py::test_create_agent_forwards_workspace_and_validates_open, backend/tests/unit/api/test_agents_endpoint.py::test_list_agents_workspace_filter_validates_open_and_forwards -->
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
- [x] The `/agents/snippets` snippet library lists snippets with folder
      navigation and folder creation, debounced search and tag filter chips
      backed by URL query state, renders the latest version as escaped
      plain-text source, creates and edits snippets with folder and tag
      assignment (adding a version only when the body changed), and deletes
      snippets through a dialog that surfaces a referenced-snippet usage conflict
      (`frontend/src/views/agents/AgentSnippetsView.vue`,
      `frontend/src/__tests__/AgentSnippetsView.spec.ts`)
      <!-- behaviour: agents-06 | tests: frontend/src/__tests__/AgentSnippetsView.spec.ts::loads snippets and renders source as escaped plain text, frontend/src/__tests__/AgentSnippetsView.spec.ts::supports search query state and creates a snippet from the editor, frontend/src/__tests__/AgentSnippetsView.spec.ts::shows the empty folder state when a folder filter matches no snippets, frontend/src/__tests__/AgentSnippetsView.spec.ts::creates a folder and refreshes the folder list, frontend/src/__tests__/AgentSnippetsView.spec.ts::does not create a new version when the edited body is unchanged, frontend/src/__tests__/AgentSnippetsView.spec.ts::blocks deletion with the server usage conflict and keeps the snippet, frontend/src/__tests__/AgentSnippetsView.spec.ts::removes a deleted snippet and announces success -->
- [x] The pipeline editor's sandbox_agent inspector selects an agent and pins
      one exact published version UUID for save (bound non-published legacy pins
      remain visible as disabled unavailable options), shows the
      agent-on-runner summary beside the existing runner selector/effective
      runner/source, keeps legacy inline prompt/commands when no version is
      pinned, blocks saving a newly chosen agent until an exact version is
      pinned (or the explicit legacy no-pinned-version option is chosen), and
      displays server-owned validation for kind, published state,
      harness/capability, model-class resolution and environment-profile
      failures without client-fabricated mismatch badges
      (`frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts`,
      `frontend/src/components/pipeline/NodeAgentVersionSection.spec.ts`,
      `frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts`)
      <!-- behaviour: agents-07 | tests: frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::pins an exact agent version on save and shows the agent-on-runner summary, frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::blocks saving a chosen agent without an exact version and names the node, frontend/src/__tests__/PipelineEditorViewAgentPicker.spec.ts::shows a server agent-version save refusal next to the node, frontend/tests/e2e/pipeline-editor-agent-picker.spec.ts::pins an exact version and saves it on the pipeline graph -->
- [x] Run detail renders the dispatched agent pin provenance: the pinned agent
      version number and id, resolved and bundle digests, harness, model class
      and model id, bootstrapper requirement and effective runner environment
      profile id, scope and digest, with the derived, observed and
      agent-reported blocks kept distinct and the observed bootstrap failure code
      and stage shown (`frontend/src/components/runs/RunAgentProvenance.vue`,
      `frontend/src/views/RunDetailView.vue`)
      <!-- behaviour: agents-08 | tests: frontend/src/__tests__/RunDetailAgentProvenance.spec.ts::renders the dispatched with provenance card from run detail, frontend/src/__tests__/RunAgentProvenance.spec.ts::renders derived observed and reported provenance in separate blocks, frontend/src/__tests__/RunAgentProvenance.spec.ts::never styles agent reported output as observed, backend/tests/unit/api/test_runs_agent_provenance.py::test_build_run_response_exposes_agent_provenance_when_snapshot_has_pins -->
- [x] Agent editor and detail show an inheritance view: Based on the exact parent
      version, inherited versus changed or added lists with text and icon labels,
      a pinned-version notice, a parent-newer notice whose explicit update action
      creates a new child version pinned to the newer parent, and a read-only
      resolved preview with per-field provenance and both digests rendered as
      escaped plain text
      <!-- behaviour: agents-09 | tests: frontend/src/__tests__/AgentEditorResources.spec.ts::renders the resolved preview and inheritance lists with escaped content, frontend/src/__tests__/AgentEditorResources.spec.ts::shows a newer parent version and rebases only through the explicit action, frontend/src/__tests__/AgentsManagementViews.spec.ts::renders inheritance and resolved preview provenance on the detail page, frontend/tests/e2e/agents-management.spec.ts::shows inheritance provenance and the resolved preview on the agent detail page -->
- [x] Agent editor authors role and guidance snippets with a version-pinned
      picker and escaped preview, skill and text files with path-safety
      validation, approved MCP server refs with pinned tools hashes, narrow-only
      tool permissions and capability/model/harness fields; saved version
      payloads carry include/append/override/remove modes with stable target keys
      and path validation blocks save
      <!-- behaviour: agents-10 | tests: frontend/src/__tests__/AgentEditorResources.spec.ts::saves snippet file MCP secret and permission operations with their modes and keys, frontend/src/__tests__/AgentEditorResources.spec.ts::blocks save when a file operation loses its content, frontend/src/__tests__/agentResourceEditors.spec.ts::pins an exact snippet version and previews its body as escaped text, frontend/src/__tests__/agentResourceEditors.spec.ts::supports append mode override and remove operations on inherited snippets, frontend/src/__tests__/agentResourceEditors.spec.ts::rejects unsafe paths and requires content before adding a file, frontend/src/__tests__/agentResourceEditors.spec.ts::lists approved servers only and pins the observed tools hash, frontend/src/__tests__/agentResourceEditors.spec.ts::offers only narrowing values for an inherited restriction and prevents removing denials -->
- [x] Secret reference binding is gated behind the effective secret.use
      permission: without it references are read-only with an explanatory notice
      and secret_refs is omitted from the update payload so existing bindings are
      preserved; references are validated as secretref:// or template references
      and never secret values
      <!-- behaviour: agents-11 | tests: frontend/src/__tests__/AgentEditorResources.spec.ts::keeps secret references read-only and omits them from the payload without secret.use, frontend/src/__tests__/agentResourceEditors.spec.ts::shows a read-only notice without secret.use and never renders values, frontend/src/__tests__/agentResourceEditors.spec.ts::binds validated references only and overrides inherited env keys -->
- [x] The versions page offers a read-only comparison of two saved versions,
      fetching each version preview and rendering two-column resolved summaries
      plus added, removed and changed field lists with escaped plain text, and
      reports self-comparison or fetch errors inline
      <!-- behaviour: agents-12 | tests: frontend/src/__tests__/AgentsManagementViews.spec.ts::compares two agent versions read-only from the versions page, frontend/src/__tests__/agentResourceEditors.spec.ts::renders two-column summaries with added removed and changed items, frontend/src/__tests__/agentResourceEditors.spec.ts::renders no-change loading error and retry states -->
- [x] Agent and agent-version responses expose parent_agent_id and
      parent_agent_name (and current_version_parent_agent_id/name on agents) so
      the editor and detail page render Based on the parent agent name and
      version; the editor fetches the parent agent's versions directly with
      cursor pagination, auto-detects a newer parent version and rebases a draft
      without sending masked secret references while preserving stored secret
      refs
      <!-- behaviour: agents-13 | tests: backend/tests/unit/api/test_farna_agents_api.py::test_agent_version_parent_agent_metadata_and_rebase_preserves_secret_refs, frontend/src/__tests__/AgentEditorResources.spec.ts::loads a cross-agent parent directly with cursor pagination and shows its name, frontend/src/__tests__/AgentEditorResources.spec.ts::shows a newer parent version and rebases only through the explicit action, frontend/src/__tests__/AgentsManagementViews.spec.ts::renders the parent agent name on the detail page when provided -->

## Known Gaps

- The secret reference picker accepts validated `secretref://` references and
  inherits known environment keys; no REST endpoint lists vault key names, so a
  live vault key catalogue is not shown in the UI.
- Tool permission editing covers the seven named categories; a local wildcard
  entry is preserved from an existing version but not editable as a single
  control.
