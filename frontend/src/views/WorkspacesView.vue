<template>
  <div class="page-wide" data-testid="workspaces-page">
    <PageHeader
      :title="$t('views.WorkspacesView.title')"
      :subtitle="$t('views.WorkspacesView.subtitle')"
    >
      <template #right>
        <Button v-if="isAdmin" data-testid="workspaces-create" @click="openCreate($event)">
          {{ $t('views.WorkspacesView.new_workspace') }}
        </Button>
      </template>
    </PageHeader>

    <p class="mt-4 max-w-3xl text-sm text-muted-foreground" data-testid="workspaces-intro">
      {{ $t('views.WorkspacesView.intro') }}
    </p>

    <output
      v-if="statusMessage"
      ref="statusRef"
      tabindex="-1"
      class="mt-4 block text-sm text-success-text"
      aria-live="polite"
      data-testid="workspaces-status"
    >{{ statusMessage }}</output>

    <p
      v-if="lookupNotice"
      class="mt-2 text-xs text-muted-foreground"
      aria-live="polite"
      data-testid="workspaces-lookup-notice"
    >{{ lookupNotice }}</p>

    <TableSkeleton
      v-if="loading"
      class="mt-6"
      :columns="columnCount"
      :rows="4"
      :aria-label="$t('views.WorkspacesView.loading')"
      data-testid="workspaces-loading"
    />

    <ErrorAlert
      v-else-if="loadError"
      class="mt-6"
      :message="loadError"
      :on-retry="() => loadWorkspaces()"
      data-testid="workspaces-load-error"
    />

    <EmptyState
      v-else-if="workspaces.length === 0"
      class="mt-6"
      :title="$t('views.WorkspacesView.empty_title')"
      :description="$t('views.WorkspacesView.empty_description')"
      data-testid="workspaces-empty"
    >
      <Button v-if="isAdmin" data-testid="workspaces-empty-create" @click="openCreate($event)">
        {{ $t('views.WorkspacesView.create_first_workspace') }}
      </Button>
    </EmptyState>

    <div v-else class="mt-6" data-testid="workspaces-list">
      <div v-if="showFilter" class="mb-4">
        <SearchInput
          v-model="query"
          :aria-label="$t('views.WorkspacesView.filter_label')"
          :placeholder="$t('views.WorkspacesView.filter_placeholder')"
          clearable
          :clear-label="$t('views.WorkspacesView.filter_clear')"
          data-testid="workspaces-filter-input"
          class="w-full sm:w-80"
        />
      </div>

      <p
        v-if="showFilter && groups.length === 0"
        class="text-sm text-muted-foreground"
        data-testid="workspaces-filter-empty"
      >
        {{ $t('views.WorkspacesView.filter_empty') }}
      </p>

      <div v-else class="space-y-6">
        <section v-for="group in groups" :key="group.key" :aria-label="group.label || undefined">
          <h2
            v-if="group.label"
            class="mb-2 text-sm font-semibold uppercase tracking-wider text-muted-foreground"
          >
            {{ $t('views.WorkspacesView.group_heading', { label: group.label, count: group.rows.length }) }}
          </h2>
          <div class="table-wrapper">
            <table class="w-full text-left text-sm">
              <thead>
                <tr>
                  <th scope="col" class="table-header">{{ $t('views.WorkspacesView.column_name') }}</th>
                  <th scope="col" class="table-header">{{ $t('views.WorkspacesView.column_owner_team') }}</th>
                  <th scope="col" class="table-header">{{ $t('views.WorkspacesView.column_visibility') }}</th>
                  <th scope="col" class="table-header table-cell-numeric">{{ $t('views.WorkspacesView.column_items') }}</th>
                  <th scope="col" class="table-header">{{ $t('views.WorkspacesView.column_created') }}</th>
                  <th v-if="isAdmin" scope="col" class="table-header table-cell-numeric">{{ $t('views.WorkspacesView.column_actions') }}</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="workspace in group.rows"
                  :key="workspace.id"
                  class="hover:bg-muted/30 transition-colors"
                  :data-testid="`workspaces-row-${workspace.id}`"
                >
                  <td class="table-cell">
                    <p class="font-medium">{{ workspace.name }}</p>
                    <p v-if="workspace.description" class="text-sm text-muted-foreground">{{ workspace.description }}</p>
                    <p v-if="showsAdminViewMarker(workspace)" class="mt-1">
                      <Badge
                        variant="info"
                        :data-testid="`workspaces-admin-view-marker-${workspace.id}`"
                      >
                        {{ $t('views.WorkspacesView.admin_view_marker', { team: teamLabel(workspace.owner_team_id) }) }}
                      </Badge>
                    </p>
                  </td>
                  <td class="table-cell">{{ teamLabel(workspace.owner_team_id) }}</td>
                  <td class="table-cell">{{ visibilityLabel(workspace) }}</td>
                  <td class="table-cell table-cell-numeric">{{ itemCountLabel(workspace) }}</td>
                  <td class="table-cell">{{ formatDateShort(workspace.created_at) }}</td>
                  <td v-if="isAdmin" class="table-cell table-cell-numeric">
                    <TableActions :actions="rowActions(workspace)" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>

    <WorkspaceFormDialog
      v-if="formOpen"
      :open="formOpen"
      :workspace="editing"
      @update:open="onFormClosed"
      @saved="onSaved"
    />

    <WorkspaceDeleteDialog
      v-if="deleteOpen && deleteTarget"
      :open="deleteOpen"
      :workspace="deleteTarget"
      @update:open="onDeleteClosed"
      @deleted="onDeleted"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import TableActions from '../components/shared/TableActions.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import WorkspaceFormDialog from '../components/workspaces/WorkspaceFormDialog.vue'
import WorkspaceDeleteDialog from '../components/workspaces/WorkspaceDeleteDialog.vue'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import { useCurrentUser } from '../composables/useCurrentUser'
import { formatDateShort } from '../lib/formatDate'

type WorkspaceItem = components['schemas']['WorkspaceResponse']
type TeamMembership = components['schemas']['MyTeamResponse']

interface WorkspaceRow extends WorkspaceItem {
  itemCount: number | null
}

interface WorkspaceGroup {
  key: string
  label: string
  rows: WorkspaceRow[]
}

const GROUP_THRESHOLD = 8

const { t } = useI18n()
const { orgRole } = useCurrentUser()

const isAdmin = computed(() => orgRole.value === 'admin')

const workspaces = ref<WorkspaceRow[]>([])
const loading = ref(true)
const loadError = ref('')
const statusMessage = ref('')
const query = ref('')
const teamNames = ref<Record<string, string>>({})
const myTeamIds = ref<Set<string>>(new Set())
const membershipKnown = ref(false)
const statusRef = ref<HTMLElement | null>(null)
const teamLookupFailed = ref(false)
const countLookupFailed = ref(false)

const formOpen = ref(false)
const editing = ref<WorkspaceItem | null>(null)
const deleteOpen = ref(false)
const deleteTarget = ref<WorkspaceRow | null>(null)

let createTrigger: HTMLElement | null = null
let editTrigger: HTMLElement | null = null
let deleteTrigger: HTMLElement | null = null
let loadSequence = 0

const columnCount = computed(() => (isAdmin.value ? 6 : 5))
const lookupNotice = computed(() => teamLookupFailed.value || countLookupFailed.value ? t('views.WorkspacesView.lookup_warning') : '')
const showFilter = computed(() => workspaces.value.length > GROUP_THRESHOLD)

const filtered = computed<WorkspaceRow[]>(() => {
  if (!showFilter.value) return workspaces.value
  const needle = query.value.trim().toLowerCase()
  if (!needle) return workspaces.value
  return workspaces.value.filter((workspace) =>
    [workspace.name, workspace.description ?? '', teamLabel(workspace.owner_team_id), visibilityLabel(workspace)]
      .some((value) => value.toLowerCase().includes(needle)),
  )
})

const groups = computed<WorkspaceGroup[]>(() => {
  if (!showFilter.value) return [{ key: 'all', label: '', rows: filtered.value }]
  const grouped = new Map<string, WorkspaceRow[]>()
  for (const workspace of filtered.value) {
    const key = workspace.owner_team_id ?? 'none'
    const existing = grouped.get(key)
    if (existing) existing.push(workspace)
    else grouped.set(key, [workspace])
  }
  return Array.from(grouped.entries()).map(([key, rows]) => ({
    key,
    label: key === 'none'
      ? t('views.WorkspacesView.group_no_owner_team')
      : t('views.WorkspacesView.group_owner_team', { team: teamLabel(key) }),
    rows,
  }))
})

function teamLabel(teamId: string | null): string {
  if (!teamId) return t('views.WorkspacesView.no_owner_team')
  return teamNames.value[teamId] ?? t('views.WorkspacesView.unknown_team', { id: teamId.slice(0, 8) })
}

function visibilityLabel(workspace: WorkspaceItem): string {
  if (workspace.visibility === 'org') return t('views.WorkspacesView.visibility_org')
  if (workspace.owner_team_id) {
    return t('views.WorkspacesView.visibility_team', { team: teamLabel(workspace.owner_team_id) })
  }
  return t('views.WorkspacesView.visibility_team_unknown')
}

function itemCountLabel(workspace: WorkspaceRow): string {
  return workspace.itemCount === null
    ? t('views.WorkspacesView.item_count_unavailable')
    : String(workspace.itemCount)
}

function showsAdminViewMarker(workspace: WorkspaceItem): boolean {
  return isAdmin.value &&
    Boolean(workspace.owner_team_id) &&
    membershipKnown.value &&
    !myTeamIds.value.has(workspace.owner_team_id as string)
}

async function fetchAllWorkspaces(): Promise<WorkspaceItem[]> {
  const items: WorkspaceItem[] = []
  for (let page = 1; ; page += 1) {
    const result = await api.GET('/api/v1/workspaces', {
      params: { query: { page, page_size: 100 } },
    })
    const data = throwOnError(result)
    const pageItems = data.items ?? []
    items.push(...pageItems)
    if (items.length >= data.total || pageItems.length === 0) return items
  }
}

async function fetchPipelineCount(workspaceId: string): Promise<number | null> {
  try {
    const result = await api.GET('/api/v1/pipelines', {
      params: { query: { workspace_id: workspaceId, page_size: 1, include_archived: true } },
    })
    if (result.error || typeof result.data?.total !== 'number') {
      countLookupFailed.value = true
      return null
    }
    return result.data.total
  } catch {
    countLookupFailed.value = true
    return null
  }
}

async function loadWorkspaces(silent = false): Promise<void> {
  const sequence = ++loadSequence
  if (!silent) loading.value = true
  loadError.value = ''
  countLookupFailed.value = false
  try {
    const items = await fetchAllWorkspaces()
    const counts = await Promise.all(items.map(async (workspace) => {
      const count = await fetchPipelineCount(workspace.id)
      return [workspace.id, count] as const
    }))
    if (sequence !== loadSequence) return
    const countMap = new Map(counts)
    workspaces.value = items.map((workspace) => ({
      ...workspace,
      itemCount: countMap.get(workspace.id) as number | null,
    }))
  } catch (err) {
    if (sequence !== loadSequence) return
    loadError.value = formatApiError(err)
  } finally {
    if (sequence === loadSequence) loading.value = false
  }
}

async function loadTeamContext(): Promise<void> {
  teamLookupFailed.value = false
  const [teamsResult, mineResult] = await Promise.allSettled([
    api.GET('/api/v1/teams', { params: { query: { page: 1, page_size: 100 } } }),
    api.GET('/api/v1/teams/my'),
  ])
  if (teamsResult.status === 'fulfilled' && !teamsResult.value.error && teamsResult.value.data) {
    const names: Record<string, string> = {}
    for (const team of teamsResult.value.data.items ?? []) names[team.id] = team.name
    teamNames.value = names
  } else {
    teamLookupFailed.value = true
  }
  if (mineResult.status === 'fulfilled' && !mineResult.value.error && Array.isArray(mineResult.value.data)) {
    const memberships = mineResult.value.data as TeamMembership[]
    myTeamIds.value = new Set(memberships.map((membership) => membership.team_id))
    membershipKnown.value = true
  } else {
    teamLookupFailed.value = true
  }
}

function focusOnNextTick(target: HTMLElement): void {
  void nextTick(() => {
    target.focus()
  })
}

function triggerOf(event: Event): HTMLElement {
  return event.currentTarget as HTMLElement
}

function openCreate(event: Event): void {
  createTrigger = triggerOf(event)
  editing.value = null
  formOpen.value = true
}

function openEdit(workspace: WorkspaceItem, event: Event): void {
  editTrigger = triggerOf(event)
  editing.value = workspace
  formOpen.value = true
}

function openDelete(workspace: WorkspaceRow, event: Event): void {
  deleteTrigger = triggerOf(event)
  deleteTarget.value = workspace
  deleteOpen.value = true
}

function rowActions(workspace: WorkspaceRow) {
  return [
    {
      key: 'edit',
      label: t('views.WorkspacesView.edit'),
      testid: `workspaces-edit-${workspace.id}`,
      onClick: (event: Event) => openEdit(workspace, event),
    },
    {
      key: 'delete',
      label: t('views.WorkspacesView.delete'),
      danger: true,
      testid: `workspaces-delete-${workspace.id}`,
      onClick: (event: Event) => openDelete(workspace, event),
    },
  ]
}

function onFormClosed(): void {
  const trigger = (editing.value ? editTrigger : createTrigger) as HTMLElement
  editing.value = null
  formOpen.value = false
  focusOnNextTick(trigger)
}

function onSaved(payload: { name: string; created: boolean }): void {
  const trigger = (payload.created ? createTrigger : editTrigger) as HTMLElement
  formOpen.value = false
  editing.value = null
  statusMessage.value = payload.created
    ? t('views.WorkspacesView.status_created', { name: payload.name })
    : t('views.WorkspacesView.status_updated', { name: payload.name })
  focusOnNextTick(trigger)
  void loadWorkspaces(true)
}

function onDeleteClosed(): void {
  const trigger = deleteTrigger as HTMLElement
  deleteOpen.value = false
  deleteTarget.value = null
  focusOnNextTick(trigger)
}

function onDeleted(payload: { id: string; name: string }): void {
  deleteOpen.value = false
  deleteTarget.value = null
  statusMessage.value = t('views.WorkspacesView.status_deleted', { name: payload.name })
  void nextTick(() => {
    ;(statusRef.value as HTMLElement).focus()
  })
  void loadWorkspaces()
}

onMounted(() => {
  void loadWorkspaces()
  void loadTeamContext()
})
</script>
