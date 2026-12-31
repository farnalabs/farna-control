---
id: feat-workspaces
prd: N/A
adr: [ADR 077 (workspace-grouping-model)]
code:
  - backend/src/farna/api/routes/workspaces.py
  - backend/src/farna/db/crud/workspace.py
  - frontend/src/views/WorkspacesView.vue
  - frontend/src/components/workspaces/WorkspaceFormDialog.vue
  - frontend/src/components/workspaces/WorkspaceDeleteDialog.vue
  - frontend/src/lib/api/workspaces.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/api/test_workspaces_core.py
  - frontend/src/__tests__/WorkspacesView.spec.ts
  - frontend/src/__tests__/workspaces-api.spec.ts
delivery-tasks: []
status: covered
---

# Workspaces

The workspace management page lists the workspaces a caller can open and lets an
organisation admin create, rename, describe, change visibility and delete them.
Phase 1 exposes org-visible workspaces only: every workspace is open to every
member of the organisation, and the team-private option is disabled with an
explanation until a later phase.

## Behaviors

- [x] The `/workspaces` page lists every workspace the caller can open with its owner team, consequence-stated visibility, pipeline item count and created date, and adds a filter and grouping by owner team once the list passes eight entries
      <!-- behaviour: workspaces-01 | tests: frontend/src/__tests__/WorkspacesView.spec.ts::lists workspaces with owner team visibility item count and created date, frontend/src/__tests__/WorkspacesView.spec.ts::groups the list and filters it once more than eight workspaces exist, frontend/src/__tests__/WorkspacesView.spec.ts::shows the empty state explaining workspaces and offers create to admins -->
- [x] Organisation admins create, rename and describe workspaces through a dialog whose visibility control states its consequences and keeps the team-private option disabled as a later phase, while non-admin callers get no create, edit or delete controls
      <!-- behaviour: workspaces-02 | tests: frontend/src/__tests__/WorkspacesView.spec.ts::creates a workspace from the dialog and announces it, frontend/src/__tests__/WorkspacesView.spec.ts::renames a workspace and saves its description, frontend/src/__tests__/WorkspacesView.spec.ts::states visibility consequences and disables the team-private option, frontend/src/__tests__/WorkspacesView.spec.ts::shows no create edit or delete controls for non-admin callers -->
- [x] Deleting a workspace is guarded: a `workspace_has_pipelines` refusal shows the blocking pipeline count and a link to the pipelines page instead of removing the workspace, while an unreferenced workspace deletes and announces the result
      <!-- behaviour: workspaces-03 | tests: frontend/src/__tests__/WorkspacesView.spec.ts::blocks delete with the referenced pipeline count and a pipelines link, frontend/src/__tests__/WorkspacesView.spec.ts::deletes an unreferenced workspace and announces it, frontend/src/__tests__/workspaces-api.spec.ts::reads the structured pipeline_count from a conflict error -->
- [x] An admin opening a workspace owned by a team they do not belong to sees an admin view marker, the load error exposes retry, and cancelling a dialog restores focus to its trigger
      <!-- behaviour: workspaces-04 | tests: frontend/src/__tests__/WorkspacesView.spec.ts::shows the admin view marker for a workspace whose owner team the admin does not belong to, frontend/src/__tests__/WorkspacesView.spec.ts::omits the admin view marker when the admin belongs to the owner team, frontend/src/__tests__/WorkspacesView.spec.ts::shows the load error with a retry that reloads, frontend/src/__tests__/WorkspacesView.spec.ts::restores focus to the create trigger when a dialog is cancelled -->

## Known Gaps

- Phase 1 exposes org-visible workspaces only; team-private workspace creation and access arrive in a later phase (ADR 077 section 12).
- The pipelines page has no workspace filter yet, so the delete-blocked link targets the pipelines page rather than a workspace-filtered pipeline list.
- Item counts count pipelines only; they can be extended to further workspace-contained definitions as those tables gain `workspace_id`.
