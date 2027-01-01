<template>
  <div>
  <!-- Outside the gate: a rejected provisioning change must stay actionable. -->
  <ScimRejectedWritesPanel />
  <DirectoryCheckPanel />
  <FeatureGate feature-name="user_management" show-disabled>
  <div class="page-wide">
    <PageHeader :title="$t('views.AdminUsersView.users_title')" :subtitle="$t('views.AdminUsersView.manage_user_accounts_and_permissions')">
      <template #right>
        <Button class="border-primary/30" data-testid="admin-users-add-user" @click="openAddUser">
          {{ $t('views.AdminUsersView.add_user') }}
        </Button>
      </template>
    </PageHeader>

    <p
      v-if="hasScimManagedUsers"
      class="mb-4 text-sm text-muted-foreground"
      data-testid="admin-users-scim-managed-hint"
    >
      {{ $t('views.AdminUsersView.scim_managed_banner') }}
    </p>

    <div class="mb-4 flex items-center">
      <Checkbox
        :model-value="showDeactivated"
        :label="$t('views.AdminUsersView.show_deactivated')"
        class="flex items-center gap-2 text-sm"
        data-testid="admin-users-show-deactivated"
        @update:model-value="onToggleShowDeactivated"
      />
    </div>

    <!-- STATE-3 (ux-conformance): the column layout is known before the first
         row arrives, so the loading placeholder is a determinate table
         skeleton (shared TableSkeleton) instead of an indeterminate spinner. -->
    <TableSkeleton
      v-if="loading"
      :columns="7"
      :rows="5"
      :aria-label="$t('common.loading')"
      data-testid="admin-users-loading"
    />

    <!-- ErrorAlert's root carries role="alert"; the wrapper must not add a
         second live region for the same message. -->
    <div v-else-if="error">
      <ErrorAlert :message="error" :on-retry="loadUsers" />
    </div>

    <EmptyState
      v-else-if="users.length === 0"
      :title="$t('views.AdminUsersView.no_users_found')"
      :description="$t('views.AdminUsersView.empty_state_description')"
    />

    <div v-else class="table-wrapper">
      <table class="w-full text-sm">
        <thead>
          <tr>
            <th class="table-header">{{ $t('views.AdminUsersView.user') }}</th>
            <th class="table-header">{{ $t('views.AdminUsersView.role') }}</th>
            <th class="table-header capitalize">{{ $t('views.AdminUsersView.status') }}</th>
            <th class="table-header">{{ $t('views.AdminUsersView.auth') }}</th>
            <th class="table-header">{{ $t('views.AdminUsersView.last_login') }}</th>
            <th class="table-header table-cell-numeric">{{ $t('views.AdminUsersView.created') }}</th>
            <th class="table-header table-cell-numeric">{{ $t('views.AdminUsersView.actions') }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr v-for="u in users" :key="u.id" class="hover:bg-muted/20 transition-colors">
            <td class="table-cell">
              <div class="flex items-center gap-2">
                <div class="avatar-ring" aria-hidden="true">
                  <div class="flex h-7 w-7 items-center justify-center rounded-full bg-primary text-xs font-bold text-primary-foreground">
                    {{ initialOf(u.display_name || u.email) }}
                  </div>
                </div>
                <div>
                  <div class="flex items-center gap-2">
                    <span class="font-medium">{{ u.display_name || u.email }}</span>
                    <span
                      v-if="u.is_system_admin"
                      class="inline-flex items-center rounded-full bg-primary/10 px-2 py-0.5 text-[10px] font-medium text-primary"
                      data-testid="admin-users-system-admin-badge"
                    >
                      {{ $t('views.AdminUsersView.system_admin_badge') }}
                    </span>
                    <span
                      v-if="u.scim_managed || u.scim_managed_anywhere"
                      class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground"
                      :title="$t('views.AdminUsersView.scim_managed_hint')"
                      data-testid="admin-users-scim-managed-badge"
                    >
                      {{ $t('views.AdminUsersView.scim_managed_badge') }}
                    </span>
                  </div>
                  <span class="block text-xs text-muted-foreground">{{ u.email }}</span>
                </div>
              </div>
            </td>
            <td class="table-cell">
              <Select
  :aria-label="$t('views.AdminUsersView.user_role_label')"
  :model-value="u.org_role"
  @update:model-value="updateRole(u, $event)"
  :placeholder="$t('views.AdminUsersView.select_role')"
   :data-testid="`admin-users-role-${u.id}`"
   append-to="body"
  :options="[{ value: 'admin', label: $t('views.AdminUsersView.admin') }, { value: 'operator', label: $t('views.AdminUsersView.operator') }, { value: 'runner', label: $t('views.AdminUsersView.runner') }, { value: 'viewer', label: $t('views.AdminUsersView.viewer') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
            </td>
            <td class="table-cell">
              <span v-if="u.is_active" class="inline-flex items-center gap-1.5 rounded-full bg-success/10 px-2.5 py-0.5 text-xs font-medium text-success-text">
                <span class="h-1.5 w-1.5 rounded-full bg-success" aria-hidden="true" />
                {{ $t('views.AdminUsersView.active') }}
              </span>
              <span v-else class="inline-flex items-center gap-1.5 rounded-full bg-destructive/10 px-2.5 py-0.5 text-xs font-medium text-destructive-text">
                <span class="h-1.5 w-1.5 rounded-full bg-destructive" aria-hidden="true" />
                {{ $t('views.AdminUsersView.inactive') }}
              </span>
            </td>
            <td class="table-cell text-xs text-muted-foreground">{{ u.auth_provider || '—' }}</td>
            <td class="table-cell">
              <span v-if="!u.last_login" class="text-xs text-muted-foreground italic">{{ $t('views.AdminUsersView.never_logged_in') }}</span>
              <span v-else class="text-xs text-muted-foreground" :title="formatDateShortWithTime(u.last_login)">
                {{ formatRelativeTime(u.last_login) }}
              </span>
            </td>
            <td class="table-cell-numeric text-xs text-muted-foreground">
              {{ u.created_at ? formatDateShort(u.created_at) : '—' }}
            </td>
            <td class="table-cell-numeric">
              <TableActions :actions="rowActions(u)" />
            </td>
          </tr>
        </tbody>
      </table>

      <div v-if="total > pageSize" class="flex justify-center items-center gap-2 py-4 border-t border-border">
        <Button variant="secondary" size="sm"
          :disabled="page <= 1"
          data-testid="admin-users-previous"
          class="px-3 py-1.5 text-sm border border-input bg-background rounded-lg disabled:opacity-30 hover:bg-accent transition-colors"
          @click="page--; loadUsers()"
        >
          {{ $t('views.AdminUsersView.previous') }}
        </Button>
        <span class="text-sm text-muted-foreground">
          {{ $t('views.AdminUsersView.page_of', { page, pages: Math.ceil(total / pageSize) }) }}
        </span>
        <Button variant="secondary" size="sm"
          :disabled="page >= Math.ceil(total / pageSize)"
          data-testid="admin-users-next"
          class="px-3 py-1.5 text-sm border border-input bg-background rounded-lg disabled:opacity-30 hover:bg-accent transition-colors"
          @click="page++; loadUsers()"
        >
          {{ $t('views.AdminUsersView.next') }}
        </Button>
      </div>
    </div>

    <!-- Pending Invitations (FAR-461) -->
    <DataCard
      class="mt-8"
      variant="bordered"
      padding="md"
      heading-level="h2"
      :title="$t('views.AdminUsersView.pending_invitations')"
      data-testid="admin-invitations-section"
    >
      <TableSkeleton
        v-if="invitationsLoading"
        :columns="5"
        :rows="5"
        :aria-label="$t('common.loading')"
        data-testid="admin-invitations-loading"
      />
      <div v-else-if="invitationsError" data-testid="admin-invitations-error">
        <ErrorAlert :message="invitationsError" :on-retry="loadInvitations" />
      </div>
      <EmptyState
        v-else-if="pendingInvitations.length === 0"
        :title="$t('views.AdminUsersView.no_pending_invitations')"
        :description="$t('views.AdminUsersView.no_pending_invitations_description')"
        data-testid="admin-invitations-empty"
      />
      <div v-else class="table-wrapper">
        <table class="w-full text-sm">
          <thead>
            <tr>
              <th class="table-header">{{ $t('common.email') }}</th>
              <th class="table-header">{{ $t('views.AdminUsersView.role') }}</th>
              <th class="table-header table-cell-numeric">{{ $t('views.AdminUsersView.invited_col') }}</th>
              <th class="table-header table-cell-numeric">{{ $t('views.AdminUsersView.expires_col') }}</th>
              <th class="table-header table-cell-numeric">{{ $t('views.AdminUsersView.actions') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="inv in pendingInvitations"
              :key="inv.id"
              class="hover:bg-muted/20 transition-colors"
              data-testid="admin-invitations-row"
            >
              <td class="table-cell">
                <span class="font-medium">{{ inv.display_name || inv.email }}</span>
                <span class="block text-xs text-muted-foreground">{{ inv.email }}</span>
              </td>
              <td class="table-cell capitalize">{{ inv.org_role }}</td>
              <td class="table-cell-numeric text-xs text-muted-foreground">
                {{ formatDateShort(inv.created_at) }}
              </td>
              <td class="table-cell-numeric text-xs text-muted-foreground">
                {{ formatDateShort(inv.expires_at) }}
              </td>
              <td class="table-cell-numeric">
                <Button variant="danger" :outlined="true" :disabled="actionLoading[inv.id]" data-testid="admin-invitations-revoke" @click="openRevoke(inv)">
                  {{ $t('views.AdminUsersView.revoke_invitation') }}
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </DataCard>

    <Notice
      v-if="flashMessage"
      :variant="flashMessage.type === 'success' ? 'success' : 'danger'"
      :icon="false"
      padding="none"
      live="polite"
      class="px-4 py-3 text-sm"
    >
      {{ flashMessage.text }}
    </Notice>

    <FormDialog
      :open="showCreate"
      @update:open="showCreate = false"
      :title="createMode === 'invite' ? $t('views.AdminUsersView.invite_user') : $t('views.AdminUsersView.create_user')"
      :confirm-text="createMode === 'invite' ? $t('views.AdminUsersView.send_invitation') : $t('common.create')"
      :loading="createLoading"
      :confirm-disabled="createLoading"
      @confirm="submitCreate"
    >
        <form class="space-y-4" @submit.prevent="submitCreate">
        <!-- StateTabs composes these stable tab test IDs from testid-prefix:
             :data-testid="'admin-users-mode-create'" and :data-testid="'admin-users-mode-invite'". -->
        <StateTabs
          :ariaLabel="$t('views.AdminUsersView.add_user_mode')"
          :model-value="createModeTabId"
          :tabs="createModeTabs"
          id-prefix="admin-users-mode"
          size="compact"
          testid-prefix="admin-users-mode"
          @update:model-value="onCreateModeSelected"
        />
        <Field
          id="adminusersview-field-4"
          :label="$t('common.email')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input v-model="newUser.email" data-testid="admin-users-create-email" type="email" class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm" required />
        </Field>
        <Field
          id="adminusersview-field-3"
          :label="$t('views.AdminModelBackendsView.display_name')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input v-model="newUser.display_name" data-testid="admin-users-create-display-name" type="text" class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm" required />
        </Field>
        <Field
          v-if="createMode === 'password'"
          id="adminusersview-field-2"
          :label="$t('common.password')"
          label-class="block text-sm font-medium mb-1"
        >
          <div class="flex gap-2">
            <Input v-model="newUser.password" data-testid="admin-users-create-password" type="password" class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm" minlength="8" required />
            <Button type="button" variant="secondary" class="shrink-0 border-primary/30" data-testid="admin-users-generate-password" @click="generatePassword">
              {{ $t('views.AdminUsersView.generate_password') }}
            </Button>
          </div>
        </Field>
        <p v-if="createMode === 'invite'" class="mt-2 text-xs text-muted-foreground">
          {{ $t('views.AdminUsersView.invite_mode_hint') }}
        </p>
        <div>
          <label for="adminusersview-field-1" class="block text-sm font-medium mb-1">{{ $t('views.AdminUsersView.role') }}</label>
          <Select
            :aria-label="$t('views.AdminUsersView.role')"
            input-id="adminusersview-field-1"
            v-model="newUser.org_role"
            :placeholder="$t('views.AdminUsersView.select_role')"
            data-testid="admin-users-create-role"
            class="w-full"
           append-to="body"
            :options="[{ value: 'runner', label: $t('views.AdminUsersView.runner') }, { value: 'operator', label: $t('views.AdminUsersView.operator') }, { value: 'admin', label: $t('views.AdminUsersView.admin') }, { value: 'viewer', label: $t('views.AdminUsersView.viewer') }]"
            option-label="label"
            option-value="value"
          >
            <template #option="{ option }">
              <span :data-value="option.value">{{ option.label }}</span>
            </template>
          </Select>
        </div>
        <p v-if="createError" class="text-sm text-destructive">{{ createError }}</p>
        <Button type="submit" hidden>{{ $t('common.create') }}</Button>
      </form>
    </FormDialog>

    <!-- Reusable credential dialog: temporary password OR invite link -->
    <Dialog
      :visible="showCredentialDialog"
      :modal="true"
      :draggable="false"
      :dismissable-mask="true"
      :style="{ width: '28rem' }"
      @update:visible="dismissCredentialDialog"
    >
      <template #header>
        <div class="text-lg font-semibold">{{ credentialTitle }}</div>
      </template>

      <template v-if="credentialKind === 'password'">
        <p v-if="credentialMode === 'reset'" class="text-sm text-muted-foreground">
          {{ $t('views.AdminUsersView.credential_body_reset', { email: credentialEmail }) }}
        </p>
        <p v-else class="text-sm text-muted-foreground">
          {{ $t('views.AdminUsersView.credential_body_created', { email: credentialEmail }) }}
        </p>
      </template>
      <template v-else>
        <p class="text-sm text-muted-foreground">
          {{ $t('views.AdminUsersView.invitation_link_created_for', { email: credentialEmail }) }}
        </p>
        <div class="my-3 flex justify-center" data-testid="admin-users-invite-qr-wrapper">
          <img
            v-if="inviteQrDataUrl"
            :src="inviteQrDataUrl"
            :alt="$t('views.AdminUsersView.invite_qr_alt')"
            class="h-40 w-40 rounded-lg border border-border bg-white p-1"
            data-testid="admin-users-invite-qr"
          />
        </div>
        <p class="mb-2 text-xs text-muted-foreground">{{ $t('views.AdminUsersView.invite_expiry_note', { expires: credentialExpiresAt }) }}</p>
      </template>

      <p class="mb-1 mt-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">{{ $t('views.AdminUsersView.credentials') }}</p>
      <div class="flex items-center gap-2 bg-muted rounded-lg px-4 py-3">
        <code class="flex-1 text-sm font-mono break-all select-all" data-testid="admin-users-credential-value">{{ credentialKind === 'password' && !credentialRevealed ? maskedCredential : credentialValue }}</code>
        <Button
          v-if="credentialKind === 'password'"
          variant="secondary"
          class="shrink-0"
          data-testid="admin-users-reveal-password"
          :aria-label="credentialRevealed ? $t('views.AdminUsersView.hide_password') : $t('views.AdminUsersView.reveal_password')"
          @click="credentialRevealed = !credentialRevealed"
        >
          {{ credentialRevealed ? $t('views.AdminUsersView.hide_password') : $t('views.AdminUsersView.reveal_password') }}
        </Button>
        <Button
          class="shrink-0"
          :data-testid="credentialKind === 'invite' ? 'admin-users-invite-copy-url' : 'admin-users-copy-password'"
          @click="copyCredential"
        >
          {{ copied ? $t('views.AdminUsersView.copied') : $t('views.AdminUsersView.copy') }}
        </Button>
      </div>
      <p
        v-if="copyError"
        role="alert"
        data-testid="admin-users-copy-error"
        class="mt-2 text-sm text-destructive"
      >
        {{ copyError }}
      </p>
      <template #footer>
        <div class="flex justify-end">
          <Button
            v-if="credentialKind === 'invite'"
            data-testid="admin-users-invite-done"
            @click="dismissCredentialDialog"
          >
            {{ $t('views.AdminUsersView.done') }}
          </Button>
          <Button
            v-else
            data-testid="admin-users-reset-done"
            @click="dismissCredentialDialog"
          >
            {{ $t('views.AdminUsersView.done') }}
          </Button>
        </div>
      </template>
    </Dialog>

    <!-- Revoke invitation confirmation -->
    <FormDialog
      v-model:open="showRevokeDialog"
      :title="$t('views.AdminUsersView.revoke_invitation')"
      :description="$t('views.AdminUsersView.confirm_revoke_invitation', { email: revokeTarget?.email ?? '' })"
      :confirm-text="$t('common.confirm')"
      confirm-severity="danger"
      width="24rem"
      cancel-test-id="admin-invitations-cancel-revoke"
      confirm-test-id="admin-invitations-confirm-revoke"
      @confirm="revokeInvitation"
    />

    <FormDialog
      v-model:open="showSystemAdminDialog"
      :title="systemAdminDialogTitle"
      :description="systemAdminDialogDescription"
      :confirm-text="systemAdminConfirmLabel"
      :confirm-severity="systemAdminTarget?.is_system_admin ? 'danger' : 'primary'"
      width="28rem"
      cancel-test-id="admin-users-system-admin-cancel"
      confirm-test-id="admin-users-system-admin-confirm"
      @confirm="confirmSystemAdminChange"
    />
  </div>
  </FeatureGate>
  </div>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import StateTabs, { type StateTab } from '../components/shared/StateTabs.vue'
import { ref, computed, onBeforeUnmount } from 'vue'
import { useI18n } from 'vue-i18n'
import QRCode from 'qrcode'
import { useApi } from '../composables/useApi'
import { useCurrentUser } from '../composables/useCurrentUser'
import { useDataFetch } from '../composables/useDataFetch'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import DataCard from '../components/ui/DataCard.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import Dialog from 'primevue/dialog'
import TableActions from '../components/shared/TableActions.vue'
import FeatureGate from '../components/FeatureGate.vue'
import ScimRejectedWritesPanel from '../components/ScimRejectedWritesPanel.vue'
import DirectoryCheckPanel from '../components/DirectoryCheckPanel.vue'
import { formatDateShort, formatDateShortWithTime, formatRelativeTime } from '../lib/formatDate'
import type { components } from '../lib/api/client'
import { generateStrongPassword } from '../utils/password'
import { passwordRuleKey, validatePasswordClient } from '../lib/passwordRules'
import Select from '../components/shared/AppSelect.vue'

interface UserItem {
  id: string
  email: string
  display_name: string
  org_role: string
  is_active: boolean
  is_system_admin: boolean
  scim_managed?: boolean
  scim_managed_anywhere?: boolean
  auth_provider: string
  created_at: string
  last_login: string | null
}

interface UserListResponse {
  items: UserItem[]
  total: number
  page: number
  page_size: number
}

type InvitationItem = components['schemas']['InvitationItem']
type InvitationListResponse = components['schemas']['InvitationListResponse']

const { t } = useI18n()
const { isSystemAdmin } = useCurrentUser()
const { get, put: httpPut, post, delete: httpDelete } = useApi()

const page = ref(1)
const pageSize = ref(50)
const showDeactivated = ref(false)

const { data: usersResp, loading, error, load: loadUsers } = useDataFetch(
  () => get<UserListResponse>(`/api/v1/admin/users?page=${page.value}&page_size=${pageSize.value}&include_deactivated=${showDeactivated.value}`).then(d => ({ data: d })),
  { initialValue: { items: [] as UserItem[], total: 0, page: 1, page_size: 50 } as UserListResponse }
)

function onToggleShowDeactivated(checked: boolean) {
  showDeactivated.value = checked
  page.value = 1
  void loadUsers()
}

const users = computed(() => usersResp.value?.items ?? [])
const total = computed(() => usersResp.value?.total ?? 0)
// The list endpoint reports scim_managed_anywhere when the account is
// SCIM-managed in the enforced target org, even if not managed in the
// caller's org. Either flag earns the badge and the visible hint.
const hasScimManagedUsers = computed(() =>
  users.value.some(u => u.scim_managed || u.scim_managed_anywhere)
)

// ── Pending invitations ──────────────────────────────────────

const { data: invitationsResp, loading: invitationsLoading, error: invitationsError, load: loadInvitations } = useDataFetch(
  () => get<InvitationListResponse>('/api/v1/admin/users/invitations?page=1&page_size=100').then(d => ({ data: d })),
  { initialValue: { items: [] as InvitationItem[], total: 0, page: 1, page_size: 100 } as InvitationListResponse }
)

const pendingInvitations = computed(() => invitationsResp.value?.items ?? [])

// ── Create / invite dialog ───────────────────────────────────

const showCreate = ref(false)
const createMode = ref<'password' | 'invite'>('password')

const createModeTabs = computed<StateTab[]>(() => [
  { id: 'create', label: t('views.AdminUsersView.mode_password') },
  { id: 'invite', label: t('views.AdminUsersView.mode_invite') },
])

/** The create tab carries the password mode; only the invite tab differs. */
const createModeTabId = computed(() => (createMode.value === 'invite' ? 'invite' : 'create'))

/** Only the two declared modes are selectable, whatever a caller sends. */
function onCreateModeSelected(id: string) {
  if (id === 'create') createMode.value = 'password'
  else if (id === 'invite') createMode.value = 'invite'
}

const createError = ref('')
const createLoading = ref(false)
const newUser = ref({ email: '', display_name: '', password: '', org_role: 'runner' })

function resetNewUser() {
  newUser.value = { email: '', display_name: '', password: '', org_role: 'runner' }
}

function openAddUser() {
  createMode.value = 'password'
  createError.value = ''
  resetNewUser()
  showCreate.value = true
}

function submitCreate() {
  if (createMode.value === 'invite') return sendInvite()
  return createUser()
}

// ─── Credential dialog (shared: temp password / invite link) ───

type CredentialKind = 'password' | 'invite'
// FAR-460: one reusable credential dialog shared by reset-password and
// create-user so the admin can copy the credential exactly once.
type CredentialMode = 'reset' | 'created'
const showCredentialDialog = ref(false)
const credentialKind = ref<CredentialKind>('password')
const credentialMode = ref<CredentialMode>('reset')
const credentialValue = ref('')
const credentialEmail = ref('')
const credentialExpiresAt = ref('')
const inviteQrDataUrl = ref('')
const credentialTitle = computed(() => {
  if (credentialKind.value === 'invite') return t('views.AdminUsersView.invitation_ready')
  return credentialMode.value === 'created'
    ? t('views.AdminUsersView.credentials')
    : t('views.AdminUsersView.password_reset')
})
const copied = ref(false)
const credentialRevealed = ref(false)
const maskedCredential = computed(() => '•'.repeat(Math.max(credentialValue.value.length, 8)))
// Clipboard failure must be visible: for a show-once secret a silent (or
// lying "Copied!") failure can lock the admin out of the credential.
const copyError = ref('')

async function showCredential(kind: CredentialKind, value: string, email: string, expiresAt = '') {
  // Clear any previous secret before swapping the dialog contents.
  dismissCredentialState()
  credentialKind.value = kind
  credentialValue.value = value
  credentialEmail.value = email
  credentialExpiresAt.value = expiresAt
  copied.value = false
  credentialRevealed.value = kind !== 'password'
  inviteQrDataUrl.value = ''
  showCredentialDialog.value = true
  if (kind === 'invite') {
    try {
      inviteQrDataUrl.value = await QRCode.toDataURL(value, { margin: 1 })
    } catch {
      inviteQrDataUrl.value = '' // QR is a convenience — copy link still works.
    }
  }
}

function dismissCredentialState() {
  credentialValue.value = ''
  credentialEmail.value = ''
  credentialExpiresAt.value = ''
  inviteQrDataUrl.value = ''
  copied.value = false
  credentialRevealed.value = false
  copyError.value = ''
}

function dismissCredentialDialog() {
  showCredentialDialog.value = false
  // Minor b: the secret must not linger in component memory once dismissed.
  dismissCredentialState()
}

let copyTimeout: ReturnType<typeof setTimeout> | null = null

async function copyCredential() {
  copyError.value = ''
  if (copyTimeout) clearTimeout(copyTimeout)
  try {
    await navigator.clipboard.writeText(credentialValue.value)
    copied.value = true
    copyTimeout = setTimeout(() => { copied.value = false }, 2000)
  } catch {
    copied.value = false
    copyError.value = t('views.AdminUsersView.copy_failed_manual')
  }
}

// ── Flash + user actions ─────────────────────────────────────

const flashMessage = ref<{ type: 'success' | 'error'; text: string } | null>(null)
const actionLoading = ref<Record<string, boolean>>({})
let flashTimeout: ReturnType<typeof setTimeout> | null = null

function initialOf(name: string): string {
  return Array.from(name).at(0)?.toLocaleUpperCase() ?? '?'
}

function showFlash(type: 'success' | 'error', text: string) {
  flashMessage.value = { type, text }
  if (flashTimeout) clearTimeout(flashTimeout)
  flashTimeout = setTimeout(() => { flashMessage.value = null }, 4000)
}

function updateUserInList(data: UserItem) {
  // Query data is deep-readonly (FAR-630/FAR-645): `users` is a computed over
  // the vue-query response, so `users.value[idx] = ...` would be silently
  // dropped. Replace the whole response through the writable computed instead.
  if (!usersResp.value) return
  usersResp.value = {
    ...usersResp.value,
    items: usersResp.value.items.map(u => (u.id === data.id ? data : u)),
  }
}

async function updateRole(u: UserItem, newRole: unknown) {
  const prevRole = u.org_role
  if (prevRole === String(newRole)) return
  u.org_role = String(newRole)
  actionLoading.value[u.id] = true
  try {
    const data = await httpPut<UserItem>(`/api/v1/admin/users/${u.id}`, { org_role: newRole })
    updateUserInList(data)
    showFlash('success', t('views.AdminUsersView.role_changed_to', { role: data.org_role, email: u.email }))
  } catch (e) {
    u.org_role = prevRole
    showFlash('error', e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_update_role'))
  } finally {
    actionLoading.value[u.id] = false
  }
}

const showSystemAdminDialog = ref(false)
const systemAdminTarget = ref<UserItem | null>(null)

const systemAdminDialogTitle = computed(() =>
  systemAdminTarget.value?.is_system_admin
    ? t('views.AdminUsersView.revoke_system_admin_title')
    : t('views.AdminUsersView.grant_system_admin_title'),
)
const systemAdminDialogDescription = computed(() => {
  const email = systemAdminTarget.value?.email ?? ''
  return systemAdminTarget.value?.is_system_admin
    ? t('views.AdminUsersView.confirm_revoke_system_admin', { email })
    : t('views.AdminUsersView.confirm_grant_system_admin', { email })
})
const systemAdminConfirmLabel = computed(() =>
  systemAdminTarget.value?.is_system_admin
    ? t('views.AdminUsersView.revoke_system_admin')
    : t('views.AdminUsersView.grant_system_admin'),
)

function openSystemAdminConfirm(u: UserItem) {
  systemAdminTarget.value = u
  showSystemAdminDialog.value = true
}

async function confirmSystemAdminChange() {
  const u = systemAdminTarget.value
  if (!u) return
  const nextValue = !u.is_system_admin
  actionLoading.value[u.id] = true
  try {
    const data = await httpPut<UserItem>(`/api/v1/admin/users/${u.id}/system-admin`, { is_system_admin: nextValue })
    updateUserInList(data)
    showFlash(
      'success',
      t(
        nextValue
          ? 'views.AdminUsersView.system_admin_granted'
          : 'views.AdminUsersView.system_admin_revoked',
        { email: u.email },
      ),
    )
  } catch (e) {
    showFlash(
      'error',
      e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_update_system_admin'),
    )
  } finally {
    actionLoading.value[u.id] = false
    showSystemAdminDialog.value = false
  }
}

async function deactivate(u: UserItem) {
  actionLoading.value[u.id] = true
  try {
    const data = await post<UserItem>(`/api/v1/admin/users/${u.id}/deactivate`)
    updateUserInList(data)
    showFlash('success', t('views.AdminUsersView.user_deactivated', { email: u.email }))
  } catch (e) {
    showFlash('error', e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_deactivate_user'))
  } finally {
    actionLoading.value[u.id] = false
  }
}

async function reactivate(u: UserItem) {
  actionLoading.value[u.id] = true
  try {
    const data = await post<UserItem>(`/api/v1/admin/users/${u.id}/reactivate`)
    updateUserInList(data)
    showFlash('success', t('views.AdminUsersView.user_reactivated', { email: u.email }))
  } catch (e) {
    showFlash('error', e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_reactivate_user'))
  } finally {
    actionLoading.value[u.id] = false
  }
}

async function resetPassword(u: UserItem) {
  actionLoading.value[u.id] = true
  try {
    const data = await post<{ temporary_password: string }>(`/api/v1/admin/users/${u.id}/reset-password`)
    openCredentialDialog('reset', u.email, data.temporary_password)
  } catch {
    showFlash('error', t('views.AdminUsersView.failed_to_reset_password'))
  } finally {
    actionLoading.value[u.id] = false
  }
}

function openCredentialDialog(mode: CredentialMode, email: string, password: string) {
  credentialMode.value = mode
  void showCredential('password', password, email)
}

function rowActions(u: UserItem) {
  const actions: { key: string; label: string; onClick: () => void; disabled?: boolean; danger?: boolean }[] = []
  if (isSystemAdmin.value) {
    actions.push({
      key: 'toggle-system-admin',
      label: u.is_system_admin
        ? t('views.AdminUsersView.revoke_system_admin')
        : t('views.AdminUsersView.grant_system_admin'),
      onClick: () => openSystemAdminConfirm(u),
      disabled: actionLoading.value[u.id],
      danger: u.is_system_admin,
    })
  }
  actions.push({
    key: 'reset-password',
    label: t('views.AdminUsersView.reset_password'),
    onClick: () => resetPassword(u),
    // The backend returns 409 when the account is SCIM-managed in the enforced
    // target org, so disable for the anywhere flag too. Deactivate/reactivate
    // stay governed by current-org/caller-admin-org rules (u.scim_managed only).
    disabled: u.scim_managed || u.scim_managed_anywhere || actionLoading.value[u.id],
  })
  if (u.is_active) {
    actions.push({
      key: 'deactivate',
      label: t('views.AdminUsersView.deactivate'),
      onClick: () => deactivate(u),
      disabled: u.scim_managed || actionLoading.value[u.id],
      danger: true,
    })
  } else {
    actions.push({
      key: 'reactivate',
      label: t('views.AdminUsersView.reactivate'),
      onClick: () => reactivate(u),
      disabled: u.scim_managed || actionLoading.value[u.id],
    })
  }
  return actions
}

// ─── Create / invite submissions ────────────────────────────────

function validateEmailAndName(): string {
  const { email, display_name } = newUser.value
  if (!email || !isValidEmail(email)) {
    return t('views.AdminUsersView.please_enter_a_valid_email_address')
  }
  if (!display_name?.trim()) {
    return t('views.AdminUsersView.display_name_is_required')
  }
  return ''
}

function isValidEmail(email: string): boolean {
  const atIndex = email.indexOf('@')
  if (atIndex <= 0 || atIndex !== email.lastIndexOf('@') || atIndex === email.length - 1) return false
  const domain = email.slice(atIndex + 1)
  const dotIndex = domain.indexOf('.')
  const hasWhitespace = Array.from(email).some(character => character.trim() !== character)
  return dotIndex > 0 && dotIndex < domain.length - 1 && !hasWhitespace
}

function generatePassword() {
  newUser.value.password = generateStrongPassword()
}

async function createUser() {
  createError.value = ''
  const { email, password } = newUser.value
  const preError = validateEmailAndName()
  if (preError) {
    createError.value = preError
    return
  }
  const ruleCode = validatePasswordClient(password)
  if (ruleCode) {
    createError.value = t(passwordRuleKey(ruleCode))
    return
  }
  createLoading.value = true
  try {
    await post('/api/v1/admin/users', newUser.value)
    showCreate.value = false
    // FAR-460: surface the hand-typed credential once before it is discarded.
    openCredentialDialog('created', email, password)
    resetNewUser()
    showFlash('success', t('views.AdminUsersView.user_created', { email }))
    void loadUsers()
  } catch (e: unknown) {
    createError.value = e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_create_user')
  } finally {
    createLoading.value = false
  }
}

async function sendInvite() {
  createError.value = ''
  const { email, display_name, org_role } = newUser.value
  const preError = validateEmailAndName()
  if (preError) {
    createError.value = preError
    return
  }
  createLoading.value = true
  try {
    const data = await post<{ id: string; invite_url: string; expires_at: string }>('/api/v1/admin/users/invite', {
      email,
      display_name,
      org_role,
    })
    showCreate.value = false
    resetNewUser()
    void loadInvitations()
    await showCredential(
      'invite',
      data.invite_url,
      email,
      data.expires_at ? formatDateShort(data.expires_at) : '',
    )
    showFlash('success', t('views.AdminUsersView.invitation_sent', { email }))
  } catch (e: unknown) {
    createError.value = e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_send_invitation')
  } finally {
    createLoading.value = false
  }
}

// ── Revoke invitation ────────────────────────────────────────

const showRevokeDialog = ref(false)
const revokeTarget = ref<InvitationItem | null>(null)

function openRevoke(inv: InvitationItem) {
  revokeTarget.value = inv
  showRevokeDialog.value = true
}

async function revokeInvitation() {
  const inv = revokeTarget.value
  if (!inv) return
  actionLoading.value[inv.id] = true
  try {
    await httpDelete(`/api/v1/admin/users/invitations/${inv.id}`)
    showRevokeDialog.value = false
    showFlash('success', t('views.AdminUsersView.invitation_revoked', { email: inv.email }))
    void loadInvitations()
  } catch (e) {
    showFlash('error', e instanceof Error ? e.message : t('views.AdminUsersView.failed_to_revoke_invitation'))
  } finally {
    actionLoading.value[inv.id] = false
  }
}

onBeforeUnmount(() => {
  if (copyTimeout) clearTimeout(copyTimeout)
  if (flashTimeout) clearTimeout(flashTimeout)
})
defineExpose({ updateRole, deactivate, reactivate })

/* onMounted handled by useDataFetch */
</script>
