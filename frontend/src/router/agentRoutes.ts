import type { RouteRecordRaw } from 'vue-router'

const AgentEditorView = () => import('../views/AgentEditorView.vue')

/** Agent authoring routes. Kept separate from the router guard implementation. */
const agentRoutes: RouteRecordRaw[] = [
  {
    // FAR-2901: agents were API-only. One form view serves both the create
    // and the edit route; the route name selects the mode.
    path: '/agents/new',
    name: 'agent-create',
    component: AgentEditorView,
  },
  {
    path: '/agents/:id/edit',
    name: 'agent-edit',
    component: AgentEditorView,
  },
]

export default agentRoutes
