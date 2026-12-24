<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminSystemOrgsView.system_admin_organisations')"
      :subtitle="$t('views.AdminSystemOrgsView.crosstenant_organisation_management_system_admin_only')"
    >
      <template #right>
        <Button data-testid="admin-system-orgs-create" @click="showCreate = true">
          {{ $t('views.AdminSystemOrgsView.create_organisation') }}
        </Button>
      </template>
    </PageHeader>

    <p
      v-if="statusMessage"
      class="mt-4 text-sm text-success-text"
      role="status"
      aria-live="polite"
      data-testid="admin-system-orgs-status"
    >
      {{ statusMessage }}
    </p>

    <TableSkeleton
      v-if="loading"
      class="mt-6"
      :columns="7"
      :rows="5"
      :aria-label="$t('views.AdminSystemOrgsView.loading_organisations')"
      data-testid="admin-system-orgs-loading"
    />
    <ErrorAlert
      v-else-if="loadError"
      class="mt-6"
      :message="loadError"
      :on-retry="loadOrgs"
      data-testid="admin-system-orgs-load-error"
    />
    <EmptyState
      v-else-if="orgs.length === 0"
      class="mt-6"
      :title="$t('views.AdminSystemOrgsView.no_organisations')"
      :description="$t('views.AdminSystemOrgsView.no_organisations_description')"
      data-testid="admin-system-orgs-empty"
    />
    <template v-else>
      <DataTable
        class="mt-6"
        :columns="columns"
        :rows="pagedRows"
        :row-clickable="false"
        data-testid="admin-system-orgs-table"
      >
        <template #cell-actions="{ row }">
          <div class="flex items-center justify-end gap-1">
            <button
              type="button"
              class="rounded-md px-2 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :data-testid="`admin-system-orgs-members-${row.id}`"
              @click="openMembers(String(row.id))"
            >
              {{ $t('views.AdminSystemOrgsView.action_members') }}
            </button>
            <button
              type="button"
              class="rounded-md px-2 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :data-testid="`admin-system-orgs-rename-${row.id}`"
              @click="openRename(String(row.id))"
            >
              {{ $t('views.AdminSystemOrgsView.action_rename') }}
            </button>
            <button
              type="button"
              class="rounded-md px-2 py-1 text-xs font-medium text-destructive-text transition-colors hover:bg-destructive/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :data-testid="`admin-system-orgs-delete-${row.id}`"
              @click="openDelete(String(row.id))"
            >
              {{ $t('views.AdminSystemOrgsView.action_delete') }}
            </button>
          </div>
        </template>
      </DataTable>

      <div v-if="pageCount > 1" class="mt-4 flex justify-center">
        <Pagination
          :has-prev="page > 1"
          :has-next="page < pageCount"
          :page-label="$t('views.AdminSystemOrgsView.page_of', { page, pages: pageCount })"
          prev-testid="admin-system-orgs-prev"
          next-testid="admin-system-orgs-next"
          status-testid="admin-system-orgs-page-status"
          @prev="page -= 1"
          @next="page += 1"
        />
      </div>
    </template>

    <OrgMembersPanel
      v-if="selectedOrg"
      class="mt-6"
      :org="selectedOrg"
      @close="selectedOrgId = null"
      @changed="loadOrgs"
    />

    <OrgCreateDialog
      v-if="showCreate"
      :open="showCreate"
      @update:open="showCreate = $event"
      @created="onCreated"
    />
    <OrgRenameDialog
      v-if="renameTarget"
      :open="Boolean(renameTarget)"
      :org="renameTarget"
      @update:open="closeRename"
      @renamed="onRenamed"
    />
    <OrgDeleteDialog
      v-if="deleteTarget"
      :open="Boolean(deleteTarget)"
      :org="deleteTarget"
      @update:open="closeDelete"
      @deleted="onDeleted"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import Button from '../components/ui/Button.vue'
import DataTable, { type Column } from '../components/ui/data-table/DataTable.vue'
import Pagination from '../components/shared/Pagination.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import OrgCreateDialog from '../components/admin/orgs/OrgCreateDialog.vue'
import OrgRenameDialog from '../components/admin/orgs/OrgRenameDialog.vue'
import OrgDeleteDialog from '../components/admin/orgs/OrgDeleteDialog.vue'
import OrgMembersPanel from '../components/admin/orgs/OrgMembersPanel.vue'
import { useApi } from '../composables/useApi'
import { formatDateShort } from '../lib/formatDate'
import { orgErrorMessage, type OrgListItem } from '../components/admin/orgs/types'

const { t } = useI18n()
const { get } = useApi()

const PAGE_SIZE = 10

const orgs = ref<OrgListItem[]>([])
const loading = ref(false)
const loadError = ref('')
const statusMessage = ref('')
const page = ref(1)
const showCreate = ref(false)
const selectedOrgId = ref<string | null>(null)
const renameTarget = ref<OrgListItem | null>(null)
const deleteTarget = ref<OrgListItem | null>(null)

const columns = computed<Column[]>(() => [
  { key: 'name', label: t('views.AdminSystemOrgsView.col_name'), sortable: true },
  { key: 'slug', label: t('views.AdminSystemOrgsView.col_slug'), sortable: true },
  { key: 'plan', label: t('views.AdminSystemOrgsView.col_plan') },
  { key: 'status', label: t('views.AdminSystemOrgsView.col_status') },
  { key: 'members', label: t('views.AdminSystemOrgsView.col_members'), numeric: true, sortable: true },
  { key: 'created', label: t('views.AdminSystemOrgsView.col_created') },
  { key: 'actions', label: t('views.AdminSystemOrgsView.col_actions') },
])

const rows = computed(() =>
  orgs.value.map((org) => ({
    id: org.id,
    testid: `admin-system-orgs-row-${org.id}`,
    name: org.name,
    slug: org.slug,
    plan: org.plan_id || '—',
    status: org.status,
    members: org.member_count,
    created: formatDateShort(org.created_at),
  })),
)

const pageCount = computed(() => Math.max(1, Math.ceil(orgs.value.length / PAGE_SIZE)))
const pagedRows = computed(() =>
  rows.value.slice((page.value - 1) * PAGE_SIZE, page.value * PAGE_SIZE),
)
const selectedOrg = computed(() => orgs.value.find((org) => org.id === selectedOrgId.value) ?? null)

watch(orgs, () => {
  if (page.value > pageCount.value) page.value = pageCount.value
})

async function loadOrgs(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const result = await get<OrgListItem[]>('/api/v1/admin/orgs')
    orgs.value = Array.isArray(result) ? result : []
  } catch (err) {
    loadError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    loading.value = false
  }
}

onMounted(loadOrgs)

function findOrg(id: string): OrgListItem | null {
  return orgs.value.find((org) => org.id === id) ?? null
}

function openMembers(id: string): void {
  selectedOrgId.value = id
}

function openRename(id: string): void {
  renameTarget.value = findOrg(id)
}

function openDelete(id: string): void {
  deleteTarget.value = findOrg(id)
}

function closeRename(open: boolean): void {
  if (!open) renameTarget.value = null
}

function closeDelete(open: boolean): void {
  if (!open) deleteTarget.value = null
}

function onCreated(): void {
  showCreate.value = false
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_created')
  void loadOrgs()
}

function onRenamed(): void {
  renameTarget.value = null
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_renamed')
  void loadOrgs()
}

function onDeleted(orgId: string): void {
  deleteTarget.value = null
  if (selectedOrgId.value === orgId) selectedOrgId.value = null
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_deleted')
  void loadOrgs()
}
</script>
