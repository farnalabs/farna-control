<template>
  <FeatureGate feature-name="team_rbac" show-disabled>
    <div class="page-wide">
    <PageHeader :title="$t('views.SettingsTeamsView.page_title')" :subtitle="$t('views.SettingsTeamsView.page_subtitle')">
      <template #right>
        <Button class="border-primary/30 hover:border-primary/60" data-testid="settings-teams-create-team" @click="showCreateForm = true">
          {{ $t('views.SettingsTeamsView.create_team') }}
        </Button>
      </template>
    </PageHeader>

    <LoadingSpinner v-if="loading" />
    <ErrorAlert v-else-if="error" :message="error" :on-retry="loadTeams" />

    <div v-if="!loading && !error">
      <DataCard
        v-if="showCreateForm"
        padding="lg"
        class="max-w-3xl"
        :title="$t('views.SettingsTeamsView.new_team')"
        heading-level="h2"
      >
        <div class="space-y-4">
          <Field id="settingsteamsview-field-2" :label="$t('views.SettingsTeamsView.name')">
            <Input
              v-model="createName"
              type="text"
              data-assistant-field="name"
              data-testid="settings-teams-create-name"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.SettingsTeamsView.placeholder_name')"
            />
          </Field>
          <Field id="settingsteamsview-field-1" :label="$t('views.SettingsTeamsView.description')">
            <Textarea
              v-model="createDescription"
              rows="2"
              data-assistant-field="description"
              data-testid="settings-teams-create-description"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.SettingsTeamsView.placeholder_description')"
            />
          </Field>
          <div class="flex items-center gap-2">
            <Button :disabled="!createName.trim() || creatingTeam" data-testid="settings-teams-create-submit" @click="createTeam">
              {{ creatingTeam ? $t('views.SettingsTeamsView.creating') : $t('views.SettingsTeamsView.create') }}
            </Button>
            <Button variant="secondary" data-testid="settings-teams-create-cancel" @click="cancelCreate">
              {{ $t('views.SettingsTeamsView.cancel') }}
            </Button>
          </div>
        </div>
        <ErrorAlert v-if="createError" compact class="mt-3" :message="createError" :retryable="false" />
        <div v-if="createSuccess" class="mt-3 text-sm text-success-text">{{ createSuccess }}</div>
      </DataCard>

      <EmptyState
        v-if="teams.length === 0"
        :title="$t('views.SettingsTeamsView.no_teams_yet')"
        :description="$t('views.SettingsTeamsView.create_your_first_team_to_organize_members_and_resources')"
      />

      <div class="space-y-3">
        <BaseCard v-for="team in teams" :key="team.id" padding="none">
          <div class="flex items-start gap-3 p-4 max-sm:flex-wrap sm:items-center" :class="{ 'border-b': expandedTeamId === team.id }">
            <Disclosure
              :open="expandedTeamId === team.id"
              :controls="'settings-teams-panel-' + team.id"
              :data-testid="'settings-teams-toggle-' + team.id"
              class="flex min-w-0 flex-1 items-start gap-3 border-none bg-transparent p-0 text-left sm:items-center"
              @update:open="toggleExpand(team.id)"
            >
              <template #trigger="{ open, chevronClass, rotationClass }">
                <ChevronRight
                  :class="[chevronClass, open && rotationClass]"
                  class="h-4 w-4 shrink-0 text-muted-foreground"
                  aria-hidden="true"
                />
                <div class="min-w-0">
                  <p class="break-words font-medium">
                    {{ team.name }}
                    <span
                      v-if="team.scim_managed"
                      class="ml-2 inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground"
                      :data-testid="'settings-teams-scim-managed-badge-' + team.id"
                    >
                      {{ $t('views.SettingsTeamsView.scim_managed_badge') }}
                    </span>
                  </p>
                  <p class="break-words text-sm text-muted-foreground">{{ team.description || '—' }}</p>
                </div>
              </template>
            </Disclosure>
            <div class="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 max-sm:ml-7 max-sm:w-full">
              <span class="text-sm text-muted-foreground">{{ $t('views.SettingsTeamsView.member_count', team.member_count) }}</span>
              <span class="text-sm text-muted-foreground" data-testid="settings-teams-owned-resource-count">
                {{ $t('views.SettingsTeamsView.owned_resource_count', { count: team.owned_resource_count ?? 0 }) }}
              </span>
              <TableActions :actions="teamActions(team)" />
            </div>
          </div>

          <section v-if="expandedTeamId === team.id" :id="'settings-teams-panel-' + team.id" class="p-4" :aria-label="$t('views.SettingsTeamsView.team_details', { name: team.name })">
            <div v-if="renameTeamId === team.id" class="mb-4 flex items-center gap-2">
              <Input :aria-label="$t('views.SettingsTeamsView.name')" v-model="renameName" type="text" data-assistant-field="name" :data-assistant-entity="'team:' + team.id" data-testid="settings-teams-rename-name" class="flex-1 rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" @keyup.enter="saveRename" />
              <Button :disabled="!renameName.trim() || renamingTeam" data-testid="settings-teams-rename-save" @click="saveRename">
                {{ renamingTeam ? $t('views.SettingsTeamsView.saving') : $t('views.SettingsTeamsView.save') }}
              </Button>
              <Button variant="secondary" data-testid="settings-teams-rename-cancel" @click="cancelRename">
                {{ $t('views.SettingsTeamsView.cancel') }}
              </Button>
            </div>

            <div v-if="deleteConfirmTeamId === team.id" class="mb-4 rounded-lg border border-destructive/50 bg-destructive/10 p-4">
              <p class="text-sm font-medium text-destructive-text">{{ $t('views.SettingsTeamsView.delete_confirm_title', { name: team.name }) }}</p>
              <p class="mt-1 text-sm text-destructive-text">{{ $t('views.SettingsTeamsView.this_action_cannot_be_undone') }}</p>
              <div class="mt-3 flex items-center gap-2">
                <Button variant="danger" :disabled="deletingTeam" data-testid="settings-teams-delete-confirm" @click="deleteTeam(team.id)">
                  {{ deletingTeam ? $t('views.SettingsTeamsView.deleting') : $t('views.SettingsTeamsView.delete') }}
                </Button>
                <Button variant="secondary" data-testid="settings-teams-delete-cancel" @click="deleteConfirmTeamId = null; deleteError = null">
                  {{ $t('views.SettingsTeamsView.cancel') }}
                </Button>
                <div v-if="deleteError" class="mt-2 text-sm text-destructive-text">{{ deleteError }}</div>
              </div>
            </div>

            <p v-if="team.scim_managed" class="mb-3 text-sm text-muted-foreground" data-testid="settings-teams-scim-managed-hint">
              {{ $t('views.SettingsTeamsView.scim_managed_hint') }}
            </p>

            <h3 class="mb-3 text-sm font-semibold text-muted-foreground uppercase tracking-wider">{{ $t('views.SettingsTeamsView.members') }}</h3>

            <div v-if="membersLoading[team.id]" class="flex items-center justify-center py-4">
              <LoadingSpinner />
            </div>
            <ErrorAlert v-else-if="membersError[team.id]" compact class="mb-3" :message="membersError[team.id]" :retryable="false">
              <template #actions>
                <Button variant="link" size="sm" class="underline" data-testid="settings-teams-members-retry" @click="loadMembers(team.id)">{{ $t('views.SettingsTeamsView.retry') }}</Button>
              </template>
            </ErrorAlert>
            <div v-else>
              <EmptyState
                v-if="membersByTeam[team.id]?.length === 0"
                variant="bare"
                :title="$t('views.SettingsTeamsView.no_members_yet')"
              />
              <div v-else class="table-wrapper">
                <table class="w-full text-sm">
                <thead>
                  <tr>
                    <th class="table-header">{{ $t('views.SettingsTeamsView.name') }}</th>
                    <th class="table-header">{{ $t('views.SettingsTeamsView.email') }}</th>
                    <th class="table-header">{{ $t('views.SettingsTeamsView.role') }}</th>
                    <th class="table-header">{{ $t('views.SettingsTeamsView.actions') }}</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-border">
                  <template v-for="member in membersByTeam[team.id]" :key="member.id">
                  <tr>
                    <td class="table-cell max-w-0 sm:max-w-none">
                      <span class="block break-words font-medium sm:font-normal">{{ userDisplayName(member.user_id) }}</span>
                      <span class="block break-all text-xs text-muted-foreground sm:hidden">{{ userEmail(member.user_id) }}</span>
                    </td>
                    <td class="table-cell hidden text-muted-foreground sm:table-cell">{{ userEmail(member.user_id) }}</td>
                    <td class="table-cell">
                      <Select
  :aria-label="$t('views.SettingsTeamsView.aria_label_member_role')"
  v-model="member.role"
  @update:model-value="changeMemberRole(team.id, member)"
  :placeholder="$t('views.SettingsTeamsView.select_role')"
  data-testid="settings-teams-member-role"
  :options="[{ value: 'viewer', label: $t('views.SettingsTeamsView.viewer') }, { value: 'runner', label: $t('views.SettingsTeamsView.runner') }, { value: 'operator', label: $t('views.SettingsTeamsView.operator') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
                    </td>
                    <td class="table-cell-numeric">
                      <TableActions :actions="memberActions(team, member)" />
                    </td>
                  </tr>
                  <tr v-if="removeConfirmMemberId === member.id" class="bg-destructive/5">
                    <td colspan="4" class="table-cell">
                      <div class="flex items-center gap-3">
                        <span class="text-sm text-destructive-text">{{ $t('views.SettingsTeamsView.remove_member_confirm') }}</span>
                        <Button variant="danger" size="sm" :disabled="removingMember" data-testid="settings-teams-remove-confirm" @click="removeMember(team.id, member)">
                          {{ removingMember ? $t('views.SettingsTeamsView.deleting') : $t('views.SettingsTeamsView.delete') }}
                        </Button>
                        <Button variant="secondary" size="sm" data-testid="settings-teams-remove-cancel" @click="removeConfirmMemberId = null">
                          {{ $t('views.SettingsTeamsView.cancel') }}
                        </Button>
                      </div>
                    </td>
                  </tr>
                  </template>
                </tbody>
              </table>
              </div>
            </div>

            <div v-if="addMemberTeamId === team.id" class="mt-4 flex items-center gap-2 rounded-lg border bg-muted/30 p-3">
              <Select
  :aria-label="$t('views.SettingsTeamsView.aria_label_select_user')"
  v-model="addMemberUserId"
  :placeholder="$t('views.SettingsTeamsView.select_user')"
  data-testid="settings-teams-add-member-user"
  class="flex-1"
  :options="availableUsers(team.id).map(user => ({ value: user.id, label: user.display_name + '(' + user.email + ')' }))"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
              <Select
  :aria-label="$t('views.SettingsTeamsView.aria_label_select_role')"
  v-model="addMemberRole"
  :placeholder="$t('views.SettingsTeamsView.select_role')"
  data-testid="settings-teams-add-member-role"
  :options="[{ value: 'viewer', label: $t('views.SettingsTeamsView.viewer') }, { value: 'runner', label: $t('views.SettingsTeamsView.runner') }, { value: 'operator', label: $t('views.SettingsTeamsView.operator') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
              <Button :disabled="!addMemberUserId || addingMember" data-testid="settings-teams-add-member-submit" @click="addMember(team.id)">
                {{ addingMember ? $t('views.SettingsTeamsView.adding') : $t('views.SettingsTeamsView.add') }}
              </Button>
              <Button variant="secondary" data-testid="settings-teams-add-member-cancel" @click="addMemberTeamId = null">
                {{ $t('views.SettingsTeamsView.cancel') }}
              </Button>
            </div>

            <Button v-else variant="link" class="mt-3 gap-1" data-testid="settings-teams-add-member" :disabled="team.scim_managed" @click="addMemberTeamId = team.id">
              <Plus class="h-4 w-4" aria-hidden="true" />
              {{ $t('views.SettingsTeamsView.add_member') }}
            </Button>

            <div v-if="memberActionError[team.id]" class="mt-2 text-sm text-destructive">
              {{ memberActionError[team.id] }}
            </div>

            <h3 class="mb-3 mt-6 text-sm font-semibold text-muted-foreground uppercase tracking-wider">{{ $t('views.SettingsTeamsView.webhook_notifications') }}</h3>
            <TeamNotificationEndpoints :team-id="team.id" />
          </section>
        </BaseCard>
      </div>
    </div>
    </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue'
import { useI18n } from 'vue-i18n'
import { useDataFetch } from '../composables/useDataFetch'
import Button from '../components/ui/Button.vue'
import TableActions from '../components/shared/TableActions.vue'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import PageHeader from '../components/shared/PageHeader.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Disclosure from '../components/ui/Disclosure.vue'
import DataCard from '../components/ui/DataCard.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Textarea from '../components/ui/Textarea.vue'
import TeamNotificationEndpoints from '../components/TeamNotificationEndpoints.vue'
import FeatureGate from '../components/FeatureGate.vue'
import { ChevronRight, Plus } from '@lucide/vue'
import { usePlanStore } from '../stores/planStore'
import { formatApiError } from '../lib/api/formatError'
import { shortId } from '../utils/format'
import Select from '../components/shared/AppSelect.vue'

const planStore = usePlanStore()
const { t } = useI18n()

type AdminTeamItem = components['schemas']['AdminTeamItem']
type MembershipResponse = components['schemas']['MembershipResponse']
interface AdminUserListItem {
  id: string
  display_name: string | null
  email: string
}

// Query data from vue-query is deep-readonly; keep a writable local copy so
// addMember()/removeMember() member_count updates actually stick (FAR-630).
const teams = ref<AdminTeamItem[]>([])
const { loading, error, load: loadTeams } = useDataFetch<AdminTeamItem[]>(
  async () => {
    const res = await api.GET('/api/v1/admin/teams')
    if (res.error) return { error: res.error }
    const items = ((res.data?.items ?? []) as AdminTeamItem[]).map(team => ({ ...team }))
    teams.value = items
    return { data: items }
  },
  { initialValue: [] as AdminTeamItem[] }
)
const users = ref<AdminUserListItem[]>([])

const expandedTeamId = ref<string | null>(null)
const membersByTeam = ref<Record<string, MembershipResponse[]>>({})
const membersLoading = ref<Record<string, boolean>>({})
const membersError = ref<Record<string, string | null>>({})
const memberActionError = ref<Record<string, string | null>>({})

const showCreateForm = ref(false)
const createName = ref('')
const createDescription = ref('')
const creatingTeam = ref(false)
const createError = ref<string | null>(null)
const createSuccess = ref<string | null>(null)
let teamsCreateTimeout: ReturnType<typeof setTimeout> | null = null

const renameTeamId = ref<string | null>(null)
const renameName = ref('')
const renamingTeam = ref(false)

const deleteConfirmTeamId = ref<string | null>(null)
const deletingTeam = ref(false)
const deleteError = ref<string | null>(null)

const addMemberTeamId = ref<string | null>(null)
const addMemberUserId = ref('')
const addMemberRole = ref('viewer')
const addingMember = ref(false)

const removeConfirmMemberId = ref<string | null>(null)
const removingMember = ref(false)

const userMap = ref<Record<string, AdminUserListItem>>({})

function userDisplayName(userId: string): string {
  return userMap.value[userId]?.display_name ?? shortId(userId)
}

function userEmail(userId: string): string {
  return userMap.value[userId]?.email ?? ''
}

function availableUsers(teamId: string): AdminUserListItem[] {
  const memberIds = new Set((membersByTeam.value[teamId] ?? []).map(m => m.user_id))
  return users.value.filter(u => !memberIds.has(u.id))
}

async function loadUsers() {
  try {
    const { data, error: err } = await api.GET('/api/v1/admin/users')
    if (!err && data) {
      users.value = data.items
      for (const user of data.items) {
        userMap.value[user.id] = user
      }
    }
  } catch (e) {
    console.warn('Failed to load users', e)
  }
}

async function loadMembers(teamId: string) {
  membersLoading.value[teamId] = true
  membersError.value[teamId] = null
  try {
    const { data, error: err } = await api.GET('/api/v1/teams/{team_id}/members', {
      params: { path: { team_id: teamId } },
    })
    if (err) {
      membersError.value[teamId] = `${t('views.SettingsTeamsView.failed_to_load_members')} ${formatApiError(err)}`
    } else if (data) {
      membersByTeam.value[teamId] = data.items
    }
  } catch (e: unknown) {
    membersError.value[teamId] = `${t('views.SettingsTeamsView.failed_to_load_members')} ${formatApiError(e)}`
  } finally {
    membersLoading.value[teamId] = false
  }
}

function toggleExpand(teamId: string) {
  if (expandedTeamId.value === teamId) {
    expandedTeamId.value = null
    addMemberTeamId.value = null
    renameTeamId.value = null
    deleteConfirmTeamId.value = null
  } else {
    expandedTeamId.value = teamId
    renameTeamId.value = null
    deleteConfirmTeamId.value = null
    addMemberTeamId.value = null
    if (!membersByTeam.value[teamId]) {
      void loadMembers(teamId)
    }
  }
}

function cancelCreate() {
  showCreateForm.value = false
  createName.value = ''
  createDescription.value = ''
  createError.value = null
  createSuccess.value = null
}

async function createTeam() {
  if (!createName.value.trim()) return
  creatingTeam.value = true
  createError.value = null
  createSuccess.value = null
  try {
    const { data, error: err } = await api.POST('/api/v1/admin/teams', {
      body: {
        name: createName.value.trim(),
        description: createDescription.value.trim() || null,
      },
    })
    if (err) {
      createError.value = formatApiError(err)
    } else if (data) {
      createSuccess.value = t('views.SettingsTeamsView.team_created', { name: data.name })
      createName.value = ''
      createDescription.value = ''
      await loadTeams()
      if (teamsCreateTimeout) clearTimeout(teamsCreateTimeout)
      teamsCreateTimeout = setTimeout(() => { createSuccess.value = null; showCreateForm.value = false }, 1500)
    }
  } catch (e: unknown) {
    createError.value = formatApiError(e)
  } finally {
    creatingTeam.value = false
  }
}

function startRename(team: AdminTeamItem) {
  renameTeamId.value = team.id
  renameName.value = team.name
  deleteConfirmTeamId.value = null
  addMemberTeamId.value = null
}

function cancelRename() {
  renameTeamId.value = null
  renameName.value = ''
}

async function saveRename() {
  if (!renameTeamId.value || !renameName.value.trim()) return
  renamingTeam.value = true
  try {
    const team = teams.value.find(t => t.id === renameTeamId.value)
    const { error: err } = await api.PUT('/api/v1/admin/teams/{team_id}', {
      params: { path: { team_id: renameTeamId.value } },
      body: {
        name: renameName.value.trim(),
        expected_updated_at: team?.updated_at || undefined,
      },
    })
    if (err) {
      memberActionError.value[renameTeamId.value] = `${t('views.SettingsTeamsView.rename_failed')} ${formatApiError(err)}`
    } else {
      renameTeamId.value = null
      renameName.value = ''
      await loadTeams()
    }
  } catch (e: unknown) {
    memberActionError.value[renameTeamId.value ?? ''] = `${t('views.SettingsTeamsView.rename_failed')} ${formatApiError(e)}`
  } finally {
    renamingTeam.value = false
  }
}

function confirmDelete(team: AdminTeamItem) {
  deleteConfirmTeamId.value = team.id
  renameTeamId.value = null
  addMemberTeamId.value = null
  deleteError.value = null
}

async function deleteTeam(teamId: string) {
  deletingTeam.value = true
  deleteError.value = null
  try {
    const { error: err, response } = await api.DELETE('/api/v1/admin/teams/{team_id}', {
      params: { path: { team_id: teamId } },
    })
    if (err) {
      deleteError.value = formatApiError(err)
    } else if (response.status === 204 || response.ok) {
      deleteConfirmTeamId.value = null
      expandedTeamId.value = null
      await loadTeams()
    }
  } catch (e: unknown) {
    deleteError.value = formatApiError(e)
  } finally {
    deletingTeam.value = false
  }
}

async function addMember(teamId: string) {
  if (!addMemberUserId.value) return
  addingMember.value = true
  memberActionError.value[teamId] = ''
  try {
    const { data, error: err } = await api.POST('/api/v1/teams/{team_id}/members', {
      params: { path: { team_id: teamId } },
      body: {
        user_id: addMemberUserId.value,
        role: addMemberRole.value,
      },
    })
    if (err) {
      memberActionError.value[teamId] = `${t('views.SettingsTeamsView.add_member_failed')} ${formatApiError(err)}`
    } else if (data) {
      membersByTeam.value[teamId] = [...(membersByTeam.value[teamId] ?? []), data]
      addMemberUserId.value = ''
      addMemberRole.value = 'viewer'
      addMemberTeamId.value = null
      const team = teams.value.find(t => t.id === teamId)
      if (team) team.member_count++
    }
  } catch (e: unknown) {
    memberActionError.value[teamId] = `${t('views.SettingsTeamsView.add_member_failed')} ${formatApiError(e)}`
  } finally {
    addingMember.value = false
  }
}

async function changeMemberRole(teamId: string, member: MembershipResponse) {
  memberActionError.value[teamId] = ''
  try {
    const { data, error: err } = await api.PATCH('/api/v1/teams/{team_id}/members/{membership_id}', {
      params: { path: { team_id: teamId, membership_id: member.id } },
      body: { role: member.role },
    })
    if (err) {
      memberActionError.value[teamId] = `${t('views.SettingsTeamsView.role_change_failed')} ${formatApiError(err)}`
      await loadMembers(teamId)
    } else if (data) {
      membersByTeam.value[teamId] = membersByTeam.value[teamId].map(m => m.id === data.id ? data : m)
    }
  } catch (e: unknown) {
    memberActionError.value[teamId] = `${t('views.SettingsTeamsView.role_change_failed')} ${formatApiError(e)}`
    await loadMembers(teamId)
  }
}

async function removeMember(teamId: string, member: MembershipResponse) {
  memberActionError.value[teamId] = ''
  removingMember.value = true
  try {
    const { error: err, response } = await api.DELETE('/api/v1/teams/{team_id}/members/{membership_id}', {
      params: { path: { team_id: teamId, membership_id: member.id } },
    })
    if (err) {
      memberActionError.value[teamId] = `${t('views.SettingsTeamsView.remove_failed')} ${formatApiError(err)}`
    } else if (response.status === 204 || response.ok) {
      membersByTeam.value[teamId] = membersByTeam.value[teamId].filter(m => m.id !== member.id)
      const team = teams.value.find(t => t.id === teamId)
      if (team) team.member_count--
      removeConfirmMemberId.value = null
    }
  } catch (e: unknown) {
    memberActionError.value[teamId] = `${t('views.SettingsTeamsView.remove_failed')} ${formatApiError(e)}`
  } finally {
    removingMember.value = false
  }
}

onBeforeUnmount(() => {
  if (teamsCreateTimeout) clearTimeout(teamsCreateTimeout)
})

function teamActions(team: AdminTeamItem) {
  return [
    {
      key: 'rename',
      label: t('views.SettingsTeamsView.rename'),
      onClick: () => startRename(team),
      disabled: team.scim_managed,
    },
    {
      key: 'delete',
      label: t('views.SettingsTeamsView.delete'),
      onClick: () => confirmDelete(team),
      danger: true,
      disabled: team.scim_managed,
    },
  ]
}

function memberActions(team: AdminTeamItem, member: MembershipResponse) {
  return [
    {
      key: 'remove',
      label: t('views.SettingsTeamsView.remove'),
      onClick: () => { removeConfirmMemberId.value = member.id },
      danger: true,
      disabled: team.scim_managed,
    },
  ]
}

onMounted(async () => {
  planStore.fetchPlan()
  await loadUsers()
})
</script>
