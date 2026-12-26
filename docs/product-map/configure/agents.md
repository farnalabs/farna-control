---
id: feat-agents
prd: N/A
adr: []
code:
  - frontend/src/views/agents
  - frontend/src/components/agents
  - frontend/src/views/AgentEditorView.vue
  - frontend/src/router/index.ts
  - frontend/src/config/navigation.ts
unit-tests:
  - frontend/src/__tests__/agentsNavigationScaffold.spec.ts
  - frontend/src/__tests__/AgentSnippetsView.spec.ts
  - frontend/src/__tests__/AgentEditorView.spec.ts
  - frontend/src/__tests__/CommandPalette.spec.ts
status: partial
---

# Farna Agents

Agents and Snippets navigation, routes and product-map scaffolding. `/agents` is
the Agents list route in the CONFIGURATION sidebar group with Agents and
Snippets tabs; `/agents/snippets` hosts the snippet library (folders, tags,
search, plain-text source viewer and editor, delete guard), and the agent
detail and version-history routes live under `/agents`. The four placeholder
routes (`/agents`, `/agents/snippets`, `/agents/:id`, `/agents/:id/versions`)
are `visibility: unreleased` (dev-mode only, hidden from the sidebar and normal
navigation until the agent management UIs unlock them); `/agents/new` and
`/agents/:id/edit` stay live and keep their live `/pipelines` parent so
cancelling or following the breadcrumb never bounces a normal-mode user to the
Dashboard.

## Known Gaps

- Agent list, detail, publish and version-history management UI is delivered by
  FAR-3527.
- Pipeline node picker pinned-version selection and run-detail provenance are not
  part of this scaffolding slice.
