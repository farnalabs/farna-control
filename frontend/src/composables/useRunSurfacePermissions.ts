import { useOrgRoleGate } from './usePipelineEditorPermissions'

/**
 * The minimum org role for each permission behind the actions on the run pages
 * and HITL review surfaces. A copy of the matching entries in the backend
 * registry (`backend/src/farna/auth/permissions.py`); a unit test reads that
 * file and fails if the two drift apart.
 */
export const RUN_SURFACE_PERMISSION_ROLES = {
  // POST /api/v1/runs/{run_id}/rerun
  'run.trigger': 'runner',
  // POST /api/v1/runs/{run_id}/cancel
  'run.cancel': 'runner',
  // GET /api/v1/admin/audit/evidence-pack and .../verification-key
  'audit.manage': 'admin',
  // POST /api/v1/runs/{run_id}/nodes/{node_id}/prompt/reveal
  'run.output': 'runner',
  // POST /api/v1/runs/{run_id}/hitl/{review_id}/claim
  'hitl.claim': 'runner',
  // POST .../approve and .../approve-with-modification
  'hitl.approve': 'operator',
  // POST .../reject
  'hitl.reject': 'operator',
  'agent.list': 'viewer',
  // GET /api/v1/runs/{run_id}/agent-activity (RUN-02): dedicated, admin-only
  // redacted operator view key (non-delegable in the backend registry).
  'runs.agent_activity.read': 'admin',
} as const

export type RunSurfacePermission = keyof typeof RUN_SURFACE_PERMISSION_ROLES

/**
 * What the signed-in org role may do on the run and HITL review surfaces
 * (FAR-2881).
 *
 * This only decides which controls are offered; the backend enforces access.
 * It answers the org-role question alone. A HITL gate can also require
 * membership of a particular team, and a run can sit outside the caller's team
 * boundary; the access token cannot answer either, so a control that passes
 * here can still be refused, and the page shows that refusal.
 */
export function useRunSurfacePermissions() {
  const gate = useOrgRoleGate()
  const allows = (permission: RunSurfacePermission) => gate(RUN_SURFACE_PERMISSION_ROLES[permission])

  return {
    canRerunRun: allows('run.trigger'),
    canCancelRun: allows('run.cancel'),
    canRevealPrompt: allows('run.output'),
    canClaimReview: allows('hitl.claim'),
    canApproveReview: allows('hitl.approve'),
    canRejectReview: allows('hitl.reject'),
    // FAR-3213: exporting a run's signed evidence pack and its verification key
    // is admin-only (`audit.manage`), on the Community tier.
    canExportEvidencePack: allows('audit.manage'),
    canViewAgentVersion: allows('agent.list'),
    // RUN-02: the metadata-only Agent activity view is a dedicated admin-level
    // permission surface; the backend enforces the key.
    canViewAgentActivity: allows('runs.agent_activity.read'),
  }
}
