<template>
  <section
    class="rounded-xl border border-border bg-card p-4"
    :aria-label="$t('views.AdminSystemOrgsView.members_panel_title', { name: org.name })"
    data-testid="admin-system-orgs-members-panel"
  >
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold">
          {{ $t('views.AdminSystemOrgsView.members_panel_title', { name: org.name }) }}
        </h2>
        <p class="mt-0.5 text-sm text-muted-foreground">
          {{ $t('views.AdminSystemOrgsView.members_panel_description') }}
        </p>
      </div>
      <div class="flex items-center gap-2">
        <Button data-testid="admin-system-orgs-members-add" @click="addOpen = true">
          {{ $t('views.AdminSystemOrgsView.add_member') }}
        </Button>
        <Button
          variant="secondary"
          data-testid="admin-system-orgs-members-close"
          @click="emit('close')"
        >
          {{ $t('views.AdminSystemOrgsView.close') }}
        </Button>
      </div>
    </div>

    <ErrorAlert
      v-if="actionError"
      compact
      class="mt-3"
      :message="actionError"
      data-testid="admin-system-orgs-members-action-error"
    />
    <output
      v-if="actionMessage"
      class="mt-3 block text-sm text-success-text"
      aria-live="polite"
      data-testid="admin-system-orgs-members-action-status"
    >{{ actionMessage }}</output>

    <TableSkeleton
      v-if="loading"
      class="mt-4"
      :columns="4"
      :rows="3"
      :aria-label="$t('views.AdminSystemOrgsView.loading_members')"
      data-testid="admin-system-orgs-members-loading"
    />
    <ErrorAlert
      v-else-if="loadError"
      class="mt-4"
      :message="loadError"
      :on-retry="loadMembers"
      data-testid="admin-system-orgs-members-load-error"
    />
    <EmptyState
      v-else-if="members.length === 0"
      variant="bare"
      class="mt-4"
      :title="$t('views.AdminSystemOrgsView.no_members')"
      data-testid="admin-system-orgs-members-empty"
    />
    <div v-else class="table-wrapper mt-4">
      <table class="w-full text-left text-sm" data-testid="admin-system-orgs-members-table">
        <thead>
          <tr>
            <th class="table-header">{{ $t('views.AdminSystemOrgsView.col_member_email') }}</th>
            <th class="table-header">{{ $t('views.AdminSystemOrgsView.col_member_display_name') }}</th>
            <th class="table-header">{{ $t('views.AdminSystemOrgsView.col_member_role') }}</th>
            <th class="table-header">{{ $t('views.AdminSystemOrgsView.col_member_status') }}</th>
            <th class="table-header table-cell-numeric">{{ $t('views.AdminSystemOrgsView.col_member_actions') }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr
            v-for="member in members"
            :key="member.account_id"
            :data-testid="`admin-system-orgs-member-${member.account_id}`"
          >
            <td class="table-cell">{{ member.email || '—' }}</td>
            <td class="table-cell">{{ member.display_name }}</td>
            <td class="table-cell">
              <select
                :value="member.role"
                :aria-label="`${$t('views.AdminSystemOrgsView.col_member_role')} — ${member.email || member.display_name}`"
                :disabled="busyAccountId === member.account_id"
                class="rounded-lg border border-input bg-background px-2 py-1 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
                :data-testid="`admin-system-orgs-member-role-${member.account_id}`"
                @change="onRoleChange(member, $event)"
              >
                <option v-for="r in ORG_ROLES" :key="r" :value="r">{{ roleLabels[r] }}</option>
              </select>
            </td>
            <td class="table-cell">
              <span
                v-if="member.is_active"
                class="inline-flex items-center rounded-full bg-success/10 px-2.5 py-0.5 text-xs font-medium text-success-text"
              >
                {{ $t('views.AdminSystemOrgsView.member_active') }}
              </span>
              <span
                v-else
                class="inline-flex items-center rounded-full bg-destructive/10 px-2.5 py-0.5 text-xs font-medium text-destructive-text"
              >
                {{ $t('views.AdminSystemOrgsView.member_inactive') }}
              </span>
            </td>
            <td class="table-cell-numeric">
              <Button
                variant="danger-text"
                size="sm"
                :loading="busyAccountId === member.account_id"
                :data-testid="`admin-system-orgs-member-remove-${member.account_id}`"
                @click="removeMember(member)"
              >
                {{ $t('views.AdminSystemOrgsView.remove_member') }}
              </Button>
            </td>
          </tr>
        </tbody>
      </table>
      <div v-if="total > pageSize" class="mt-3 flex justify-center">
        <Pagination
          :has-prev="page > 1"
          :has-next="page * pageSize < total"
          prev-testid="admin-system-orgs-members-prev"
          next-testid="admin-system-orgs-members-next"
          @prev="goToPage(page - 1)"
          @next="goToPage(page + 1)"
        />
      </div>
    </div>

    <OrgAddMemberDialog
      v-if="addOpen"
      :open="addOpen"
      :org-id="org.id"
      @update:open="addOpen = Boolean($event)"
      @added="onMemberAdded"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../../ui/Button.vue'
import ErrorAlert from '../../shared/ErrorAlert.vue'
import TableSkeleton from '../../shared/TableSkeleton.vue'
import EmptyState from '../../shared/EmptyState.vue'
import Pagination from '../../shared/Pagination.vue'
import OrgAddMemberDialog from './OrgAddMemberDialog.vue'
import { api } from '../../../lib/api/client'
import { throwOnError } from '../../../lib/api/formatError'
import {
  ORG_ROLES,
  orgErrorMessage,
  type OrgListItem,
  type OrgMemberItem,
} from './types'

const props = defineProps<{ org: Pick<OrgListItem, 'id' | 'name' | 'slug'> }>()
const emit = defineEmits<{
  close: []
  changed: []
}>()

const { t } = useI18n()

const pageSize = 20
const members = ref<OrgMemberItem[]>([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const loadError = ref('')
const actionError = ref('')
const actionMessage = ref('')
const busyAccountId = ref<string | null>(null)
const addOpen = ref(false)

const roleLabels = computed<Record<string, string>>(() => ({
  admin: t('views.AdminSystemOrgsView.role_admin'),
  operator: t('views.AdminSystemOrgsView.role_operator'),
  runner: t('views.AdminSystemOrgsView.role_runner'),
  viewer: t('views.AdminSystemOrgsView.role_viewer'),
}))

async function loadMembers(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const response = throwOnError(
      await api.GET('/api/v1/admin/orgs/{org_id}/members', {
        params: {
          path: { org_id: props.org.id },
          query: { page: page.value, page_size: pageSize },
        },
      }),
    )
    members.value = response?.items ?? []
    total.value = response?.total ?? 0
  } catch (err) {
    loadError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    loading.value = false
  }
}

onMounted(loadMembers)

watch(
  () => props.org.id,
  () => {
    page.value = 1
    actionError.value = ''
    actionMessage.value = ''
    void loadMembers()
  },
)

function goToPage(next: number): void {
  page.value = next
  void loadMembers()
}

function onRoleChange(member: OrgMemberItem, event: Event): void {
  const select = event.target as HTMLSelectElement
  const role = select.value
  if (role === member.role) return
  void updateRole(member, role, select)
}

async function updateRole(member: OrgMemberItem, role: string, select: HTMLSelectElement): Promise<void> {
  busyAccountId.value = member.account_id
  actionError.value = ''
  actionMessage.value = ''
  try {
    const updated = throwOnError(
      await api.PUT('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
        params: { path: { org_id: props.org.id, account_id: member.account_id } },
        body: { role },
      }),
    )
    members.value = members.value.map((item) =>
      item.account_id === member.account_id ? (updated ?? { ...item, role }) : item,
    )
    actionMessage.value = t('views.AdminSystemOrgsView.status_member_role_updated')
  } catch (err) {
    select.value = member.role
    actionError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    busyAccountId.value = null
  }
}

async function removeMember(member: OrgMemberItem): Promise<void> {
  busyAccountId.value = member.account_id
  actionError.value = ''
  actionMessage.value = ''
  try {
    throwOnError(
      await api.DELETE('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
        params: { path: { org_id: props.org.id, account_id: member.account_id } },
      }),
    )
    actionMessage.value = t('views.AdminSystemOrgsView.status_member_removed')
    if (members.value.length === 1 && page.value > 1) {
      page.value -= 1
    }
    await loadMembers()
    emit('changed')
  } catch (err) {
    actionError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    busyAccountId.value = null
  }
}

function onMemberAdded(): void {
  addOpen.value = false
  actionError.value = ''
  actionMessage.value = t('views.AdminSystemOrgsView.status_member_added')
  void reloadAfterChange()
}

async function reloadAfterChange(): Promise<void> {
  await loadMembers()
  emit('changed')
}
</script>
