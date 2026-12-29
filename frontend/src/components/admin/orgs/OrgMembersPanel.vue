<template>
  <section
    class="rounded-xl border border-border bg-card p-4"
    :aria-label="$t('views.AdminSystemOrgsView.members_panel_title', { name: org.name })"
    data-testid="admin-system-orgs-members-panel"
  >
    <CardHeader
      :title="$t('views.AdminSystemOrgsView.members_panel_title', { name: org.name })"
      :description="$t('views.AdminSystemOrgsView.members_panel_description')"
      heading-level="h2"
      data-testid="admin-system-orgs-members-header"
    >
      <template #actions>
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
      </template>
    </CardHeader>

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
      :columns="5"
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
      :description="$t('views.AdminSystemOrgsView.no_members_description')"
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
          <template v-for="member in members" :key="member.account_id">
            <tr :data-testid="`admin-system-orgs-member-${member.account_id}`">
              <td class="table-cell">{{ member.email || '—' }}</td>
              <td class="table-cell">
                {{ member.display_name }}
                <span
                  v-if="member.scim_managed"
                  class="ml-2 inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground"
                  :data-testid="`admin-system-orgs-member-scim-managed-${member.account_id}`"
                >
                  {{ $t('views.AdminSystemOrgsView.member_scim_managed') }}
                </span>
              </td>
              <td class="table-cell">
                <AppSelect
                  :aria-label="`${$t('views.AdminSystemOrgsView.col_member_role')} — ${member.display_name}`"
                  :model-value="member.role"
                  :options="roleOptions"
                  option-label="label"
                  option-value="value"
                  append-to="body"
                  :disabled="isBusy(member.account_id) || Boolean(member.deactivated_at)"
                  class="min-w-[8rem]"
                  :data-testid="`admin-system-orgs-member-role-${member.account_id}`"
                  @update:model-value="onRoleChange(member, $event)"
                />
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
                  v-if="!member.deactivated_at"
                  variant="danger-text"
                  size="sm"
                  :disabled="isBusy(member.account_id) || member.scim_managed"
                  :data-testid="`admin-system-orgs-member-remove-${member.account_id}`"
                  @click="askRemove(member)"
                >
                  {{ $t('views.AdminSystemOrgsView.remove_member') }}
                </Button>
                <Button
                  v-else
                  variant="secondary"
                  size="sm"
                  :loading="isBusy(member.account_id)"
                  :disabled="member.scim_managed"
                  :data-testid="`admin-system-orgs-member-restore-${member.account_id}`"
                  @click="restoreMember(member)"
                >
                  {{ $t('views.AdminSystemOrgsView.restore_member') }}
                </Button>
              </td>
            </tr>
            <tr v-if="removeConfirmId === member.account_id" class="bg-destructive/5">
              <td colspan="5" class="table-cell">
                <div class="flex flex-wrap items-center gap-3">
                  <span class="text-sm text-destructive-text">
                    {{ $t('views.AdminSystemOrgsView.remove_member_confirm') }}
                  </span>
                  <Button
                    variant="danger"
                    size="sm"
                    :loading="isBusy(member.account_id)"
                    :data-testid="`admin-system-orgs-member-remove-confirm-${member.account_id}`"
                    @click="removeMember(member)"
                  >
                    {{ $t('views.AdminSystemOrgsView.confirm_remove_member') }}
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    :disabled="isBusy(member.account_id)"
                    :data-testid="`admin-system-orgs-member-remove-cancel-${member.account_id}`"
                    @click="removeConfirmId = null"
                  >
                    {{ $t('common.cancel') }}
                  </Button>
                </div>
              </td>
            </tr>
          </template>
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
import CardHeader from '../../ui/CardHeader.vue'
import ErrorAlert from '../../shared/ErrorAlert.vue'
import TableSkeleton from '../../shared/TableSkeleton.vue'
import EmptyState from '../../shared/EmptyState.vue'
import Pagination from '../../shared/Pagination.vue'
import AppSelect from '../../shared/AppSelect.vue'
import OrgAddMemberDialog from './OrgAddMemberDialog.vue'
import { api } from '../../../lib/api/client'
import { throwOnError } from '../../../lib/api/formatError'
import { ORG_ROLES, orgErrorMessage, type OrgListItem, type OrgMemberItem } from './types'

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
const busyAccounts = ref<Record<string, boolean>>({})
const removeConfirmId = ref<string | null>(null)
const addOpen = ref(false)
let loadSequence = 0
let orgEpoch = 0
let nextMutationToken = 0
const mutationTokens = new Map<string, number>()

function isBusy(accountId: string): boolean {
  return Boolean(busyAccounts.value[accountId])
}

function setBusy(accountId: string, busy: boolean): void {
  if (busy) {
    busyAccounts.value = { ...busyAccounts.value, [accountId]: true }
    return
  }
  const next = { ...busyAccounts.value }
  delete next[accountId]
  busyAccounts.value = next
}

function beginMutation(accountId: string): { epoch: number; token: number } {
  const token = ++nextMutationToken
  mutationTokens.set(accountId, token)
  setBusy(accountId, true)
  return { epoch: orgEpoch, token }
}

function isCurrentMutation(accountId: string, token: number, epoch: number): boolean {
  return epoch === orgEpoch && mutationTokens.get(accountId) === token
}

function endMutation(accountId: string, token: number, epoch: number): void {
  if (epoch !== orgEpoch) return
  if (mutationTokens.get(accountId) !== token) return
  mutationTokens.delete(accountId)
  setBusy(accountId, false)
}

const roleOptions = computed(() =>
  ORG_ROLES.map((value) => ({ value, label: t(`views.AdminSystemOrgsView.role_${value}`) })),
)

async function loadMembers(): Promise<void> {
  const sequence = ++loadSequence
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
    if (sequence !== loadSequence) return
    members.value = response.items
    total.value = response.total
  } catch (err) {
    if (sequence === loadSequence) {
      loadError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
    }
  } finally {
    if (sequence === loadSequence) loading.value = false
  }
}

onMounted(loadMembers)

watch(
  () => props.org.id,
  () => {
    page.value = 1
    actionError.value = ''
    actionMessage.value = ''
    removeConfirmId.value = null
    orgEpoch += 1
    mutationTokens.clear()
    busyAccounts.value = {}
    void loadMembers()
  },
)

function goToPage(next: number): void {
  page.value = next
  void loadMembers()
}

function onRoleChange(member: OrgMemberItem, role: unknown): void {
  if (typeof role !== 'string' || role === member.role) return
  void updateRole(member, role)
}

async function updateRole(member: OrgMemberItem, role: string): Promise<void> {
  const orgId = props.org.id
  const accountId = member.account_id
  const previousRole = member.role
  const { epoch, token } = beginMutation(accountId)
  actionError.value = ''
  actionMessage.value = ''
  members.value = members.value.map((item) =>
    item.account_id === accountId ? { ...item, role } : item,
  )
  try {
    const updated = throwOnError(
      await api.PUT('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
        params: { path: { org_id: orgId, account_id: accountId } },
        body: { role },
      }),
    )
    if (!isCurrentMutation(accountId, token, epoch)) return
    members.value = members.value.map((item) => (item.account_id === accountId ? updated : item))
    actionMessage.value = t('views.AdminSystemOrgsView.status_member_role_updated')
  } catch (err) {
    if (!isCurrentMutation(accountId, token, epoch)) return
    members.value = members.value.map((item) =>
      item.account_id === accountId ? { ...item, role: previousRole } : item,
    )
    actionError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    endMutation(accountId, token, epoch)
  }
}

function askRemove(member: OrgMemberItem): void {
  actionError.value = ''
  actionMessage.value = ''
  removeConfirmId.value = member.account_id
}

async function removeMember(member: OrgMemberItem): Promise<void> {
  const orgId = props.org.id
  const accountId = member.account_id
  const { epoch, token } = beginMutation(accountId)
  actionError.value = ''
  actionMessage.value = ''
  try {
    throwOnError(
      await api.DELETE('/api/v1/admin/orgs/{org_id}/members/{account_id}', {
        params: { path: { org_id: orgId, account_id: accountId } },
      }),
    )
    if (!isCurrentMutation(accountId, token, epoch)) return
    removeConfirmId.value = null
    actionMessage.value = t('views.AdminSystemOrgsView.status_member_removed')
    await loadMembers()
    emit('changed')
  } catch (err) {
    if (isCurrentMutation(accountId, token, epoch)) {
      actionError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
    }
  } finally {
    endMutation(accountId, token, epoch)
  }
}

async function restoreMember(member: OrgMemberItem): Promise<void> {
  const orgId = props.org.id
  const accountId = member.account_id
  const { epoch, token } = beginMutation(accountId)
  actionError.value = ''
  actionMessage.value = ''
  try {
    const restored = throwOnError(
      await api.POST('/api/v1/admin/orgs/{org_id}/members/{account_id}/restore', {
        params: { path: { org_id: orgId, account_id: accountId } },
      }),
    )
    if (!isCurrentMutation(accountId, token, epoch)) return
    members.value = members.value.map((item) => (item.account_id === accountId ? restored : item))
    actionMessage.value = restored.is_active
      ? t('views.AdminSystemOrgsView.status_member_restored')
      : t('views.AdminSystemOrgsView.status_member_restored_account_inactive')
    emit('changed')
  } catch (err) {
    if (isCurrentMutation(accountId, token, epoch)) {
      actionError.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
    }
  } finally {
    endMutation(accountId, token, epoch)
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
