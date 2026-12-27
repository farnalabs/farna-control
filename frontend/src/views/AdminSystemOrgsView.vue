<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminSystemOrgsView.system_admin_organisations')"
      :subtitle="$t('views.AdminSystemOrgsView.subtitle')"
    >
      <template #right>
        <Button data-testid="admin-system-orgs-create" @click="showCreate = true">
          {{ $t('views.AdminSystemOrgsView.create_organisation') }}
        </Button>
      </template>
    </PageHeader>

    <output
      v-if="statusMessage"
      class="mt-4 block text-sm text-success-text"
      aria-live="polite"
      data-testid="admin-system-orgs-status"
    >{{ statusMessage }}</output>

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
        :rows="rows"
        :row-clickable="false"
        data-testid="admin-system-orgs-table"
      >
        <template #cell-actions="{ row }">
          <div class="flex justify-end">
            <TableActions :actions="actionsFor(String(row.id))" />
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
          @prev="goToPage(page - 1)"
          @next="goToPage(page + 1)"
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
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import Button from '../components/ui/Button.vue'
import DataTable, { type Column } from '../components/ui/data-table/DataTable.vue'
import TableActions from '../components/shared/TableActions.vue'
import Pagination from '../components/shared/Pagination.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import OrgCreateDialog from '../components/admin/orgs/OrgCreateDialog.vue'
import OrgRenameDialog from '../components/admin/orgs/OrgRenameDialog.vue'
import OrgDeleteDialog from '../components/admin/orgs/OrgDeleteDialog.vue'
import OrgMembersPanel from '../components/admin/orgs/OrgMembersPanel.vue'
import { api } from '../lib/api/client'
import { throwOnError } from '../lib/api/formatError'
import { formatDateShort } from '../lib/formatDate'
import { orgErrorMessage, type OrgListItem } from '../components/admin/orgs/types'

const { t } = useI18n()

const PAGE_SIZE = 10

const orgs = ref<OrgListItem[]>([])
const total = ref(0)
const loading = ref(false)
const loadError = ref('')
const statusMessage = ref('')
const page = ref(1)
const showCreate = ref(false)
const selectedOrgId = ref<string | null>(null)
const renameTarget = ref<OrgListItem | undefined>(undefined)
const deleteTarget = ref<OrgListItem | undefined>(undefined)
let loadSequence = 0

const columns = computed<Column[]>(() => [
  { key: 'name', label: t('views.AdminSystemOrgsView.col_name') },
  { key: 'slug', label: t('views.AdminSystemOrgsView.col_slug') },
  { key: 'plan', label: t('views.AdminSystemOrgsView.col_plan') },
  { key: 'status', label: t('views.AdminSystemOrgsView.col_status') },
  { key: 'members', label: t('views.AdminSystemOrgsView.col_members'), numeric: true },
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
    status: t(`views.AdminSystemOrgsView.status_${org.status}`),
    members: org.member_count,
    created: formatDateShort(org.created_at),
  })),
)

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / PAGE_SIZE)))
const selectedOrg = computed(() => orgs.value.find((org) => org.id === selectedOrgId.value) ?? null)

async function loadOrgs(): Promise<void> {
  const sequence = ++loadSequence
  loading.value = true
  loadError.value = ''
  try {
    const response = throwOnError(
      await api.GET('/api/v1/admin/orgs', {
        params: { query: { page: page.value, page_size: PAGE_SIZE } },
      }),
    )
    if (sequence !== loadSequence) return
    const maxPage = Math.max(1, Math.ceil(response.total / PAGE_SIZE))
    if (page.value > maxPage) {
      page.value = maxPage
      await loadOrgs()
      return
    }
    orgs.value = response.items
    total.value = response.total
  } catch (err) {
    if (sequence === loadSequence) {
      loadError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
    }
  } finally {
    if (sequence === loadSequence) loading.value = false
  }
}

onMounted(loadOrgs)

function goToPage(next: number): void {
  page.value = next
  void loadOrgs()
}

function findOrg(id: string): OrgListItem | undefined {
  return orgs.value.find((org) => org.id === id)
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

function actionsFor(id: string) {
  return [
    {
      key: 'members',
      label: t('views.AdminSystemOrgsView.action_members'),
      testid: `admin-system-orgs-members-${id}`,
      onClick: () => openMembers(id),
    },
    {
      key: 'rename',
      label: t('views.AdminSystemOrgsView.action_rename'),
      testid: `admin-system-orgs-rename-${id}`,
      onClick: () => openRename(id),
    },
    {
      key: 'delete',
      label: t('views.AdminSystemOrgsView.action_delete'),
      testid: `admin-system-orgs-delete-${id}`,
      onClick: () => openDelete(id),
      danger: true,
    },
  ]
}

function closeRename(): void {
  renameTarget.value = undefined
}

function closeDelete(): void {
  deleteTarget.value = undefined
}

function onCreated(): void {
  showCreate.value = false
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_created')
  void loadOrgs()
}

function onRenamed(): void {
  renameTarget.value = undefined
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_renamed')
  void loadOrgs()
}

function onDeleted(orgId: string): void {
  deleteTarget.value = undefined
  if (selectedOrgId.value === orgId) selectedOrgId.value = null
  statusMessage.value = t('views.AdminSystemOrgsView.status_organisation_deleted')
  void loadOrgs()
}
</script>
