import type { RouteRecordRaw } from 'vue-router'

const AgentEditorView = () => import('../views/AgentEditorView.vue')
const AgentsListView = () => import('../views/agents/AgentsListView.vue')
const AgentSnippetsView = () => import('../views/agents/AgentSnippetsView.vue')
const AgentDetailView = () => import('../views/agents/AgentDetailView.vue')
const AgentVersionsView = () => import('../views/agents/AgentVersionsView.vue')

/**
 * Agent route family, extracted from `router/index.ts` (which is at its line
 * budget) so the agents navigation scaffolding does not grow the router module.
 */
export const agentsRoutes: RouteRecordRaw[] = [
  {
    path: '/agents',
    name: 'agent-list',
    component: AgentsListView,
  },
  {
    path: '/agents/snippets',
    name: 'agent-snippets',
    component: AgentSnippetsView,
  },
  {
    path: '/agents/catalogue',
    name: 'agent-catalogue',
    component: () => import('../views/AgentCatalogueView.vue'),
  },
  {
    // FAR-2901: agents were API-only. One form view serves both the create
    // and the edit route; the route name selects the mode.
    path: '/agents/new',
    name: 'agent-create',
    component: AgentEditorView,
  },
  {
    path: '/agents/:id',
    name: 'agent-detail',
    component: AgentDetailView,
  },
  {
    path: '/agents/:id/edit',
    name: 'agent-edit',
    component: AgentEditorView,
  },
  {
    path: '/agents/:id/versions',
    name: 'agent-versions',
    component: AgentVersionsView,
  },
]
