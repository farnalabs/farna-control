<template>
  <DataCard
    v-if="visible"
    heading-level="h2"
    class="mt-6 max-w-3xl"
    data-testid="scim-clients-card"
    :title="$t('views.SettingsSsoView.scim_title')"
    :description="$t('views.SettingsSsoView.scim_description')"
  >
    <div class="space-y-4">
      <ErrorAlert v-if="loadError" :message="loadError" :on-retry="load" />

      <template v-else-if="details">
        <Notice variant="warning" :icon="false" padding="sm" class="text-sm" data-testid="scim-unverified">
          {{ $t('views.SettingsSsoView.scim_unverified') }}
        </Notice>
        <p v-if="!canCreate" class="text-sm text-muted-foreground" data-testid="scim-unavailable">
          {{ $t(unavailableReason) }}
        </p>

        <dl class="space-y-2 text-sm">
          <div>
            <dt class="font-medium">{{ $t('views.SettingsSsoView.scim_base_url') }}</dt>
            <dd class="break-all font-mono text-xs" data-testid="scim-base-url">{{ details.scim_base_url }}</dd>
          </div>
          <div>
            <dt class="font-medium">{{ $t('views.SettingsSsoView.scim_token_endpoint') }}</dt>
            <dd class="break-all font-mono text-xs" data-testid="scim-token-endpoint">{{ details.token_endpoint }}</dd>
          </div>
        </dl>

        <div v-if="details.clients.length === 0" data-testid="scim-no-clients" aria-live="polite">
          <EmptyState variant="bare" :title="$t('views.SettingsSsoView.scim_no_clients')" />
        </div>
        <ul v-else class="divide-y rounded-lg border">
          <li
            v-for="client in details.clients"
            :key="client.id"
            class="flex flex-col gap-2 p-3 sm:flex-row sm:items-center sm:justify-between"
            data-testid="scim-client-row"
          >
            <div class="min-w-0 text-sm">
              <p class="break-words font-medium">{{ client.name }}</p>
              <p class="break-all font-mono text-xs text-muted-foreground">{{ client.client_id }}</p>
              <p class="text-xs text-muted-foreground">
                {{ client.revoked_at
                  ? $t('views.SettingsSsoView.scim_revoked_on', { date: formatDateShort(client.revoked_at) })
                  : client.last_token_issued_at
                    ? $t('views.SettingsSsoView.scim_last_used', { date: formatDateShort(client.last_token_issued_at) })
                    : $t('views.SettingsSsoView.scim_never_used') }}
              </p>
              <p class="break-all text-xs text-muted-foreground" data-testid="scim-minted-by">
                {{ client.minted_by_email
                  ? $t('views.SettingsSsoView.scim_minted_by', { email: client.minted_by_email })
                  : $t('views.SettingsSsoView.scim_minted_by_unknown') }}
              </p>
              <p v-if="!client.revoked_at && !client.minted_by_authorised" class="text-xs text-destructive" data-testid="scim-creator-unauthorised">
                {{ $t('views.SettingsSsoView.scim_creator_unauthorised') }}
              </p>
            </div>
            <div v-if="!client.revoked_at" class="flex shrink-0 gap-2">
              <Button v-if="canCreate" variant="secondary" size="sm" data-testid="scim-rotate" @click="ask('rotate', client)">
                {{ $t('views.SettingsSsoView.scim_rotate') }}
              </Button>
              <Button variant="danger" size="sm" data-testid="scim-revoke" @click="ask('revoke', client)">
                {{ $t('views.SettingsSsoView.scim_revoke') }}
              </Button>
            </div>
          </li>
        </ul>

        <form v-if="canCreate" class="flex flex-col gap-2 sm:flex-row sm:items-end" @submit.prevent="create">
          <Field id="scim-client-name" class="flex-1" :label="$t('views.SettingsSsoView.scim_client_name')">
            <Input v-model="name" type="text" :aria-label="$t('views.SettingsSsoView.scim_client_name')" maxlength="255" data-testid="scim-client-name" />
          </Field>
          <Button type="submit" data-testid="scim-create" :disabled="busy || !name.trim()">
            {{ $t('views.SettingsSsoView.scim_create') }}
          </Button>
        </form>

        <p v-if="actionError" class="text-sm text-destructive" data-testid="scim-action-error" aria-live="assertive">
          {{ actionError }}
        </p>
      </template>
    </div>
  </DataCard>

  <FormDialog
    :open="pending !== null"
    :title="pending?.action === 'revoke' ? $t('views.SettingsSsoView.scim_revoke') : $t('views.SettingsSsoView.scim_rotate')"
    :confirm-text="pending?.action === 'revoke' ? $t('views.SettingsSsoView.scim_revoke') : $t('views.SettingsSsoView.scim_rotate')"
    confirm-severity="danger"
    confirm-test-id="scim-confirm"
    :loading="busy"
    @update:open="pending = null"
    @confirm="confirmPending"
  >
    <p class="text-sm text-muted-foreground">
      {{ pending?.action === 'revoke'
        ? $t('views.SettingsSsoView.scim_revoke_confirm', { name: pending?.client.name })
        : $t('views.SettingsSsoView.scim_rotate_confirm', { name: pending?.client.name }) }}
    </p>
  </FormDialog>

  <FormDialog
    :open="createdClientId !== ''"
    :title="$t('views.SettingsSsoView.scim_secret_title')"
    :confirm-text="$t('views.SettingsSsoView.scim_secret_done')"
    confirm-test-id="scim-secret-done"
    @update:open="dismissSecret"
    @confirm="dismissSecret"
  >
    <div class="space-y-3">
      <p class="text-sm text-muted-foreground">{{ $t('views.SettingsSsoView.scim_secret_warning') }}</p>
      <Field id="scim-created-client-id" :label="$t('views.SettingsSsoView.scim_client_id')">
        <Input type="text" :aria-label="$t('views.SettingsSsoView.scim_client_id')" :model-value="createdClientId" readonly data-testid="scim-created-client-id" class="font-mono" />
      </Field>
      <Field id="scim-created-client-secret" :label="$t('views.SettingsSsoView.scim_client_secret')">
        <Input :type="masked ? 'password' : 'text'" :aria-label="$t('views.SettingsSsoView.scim_client_secret')" :model-value="secret" readonly data-testid="scim-created-client-secret" class="font-mono" />
      </Field>
      <Button variant="secondary" size="sm" data-testid="scim-copy-secret" @click="copySecret">
        {{ $t('views.SettingsSsoView.scim_copy_secret') }}
      </Button>
      <p v-if="copyState" class="text-sm" data-testid="scim-copy-state" aria-live="polite">
        {{ copyState === 'copied' ? $t('views.SettingsSsoView.scim_copied') : $t('views.SettingsSsoView.scim_copy_failed') }}
      </p>
    </div>
  </FormDialog>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../../lib/api/client'
import type { components } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { formatDateShort } from '../../lib/formatDate'
import { useSecretReveal } from '../../composables/useSecretReveal'
import Button from '../ui/Button.vue'
import DataCard from '../ui/DataCard.vue'
import Field from '../ui/Field.vue'
import Input from '../ui/Input.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import FormDialog from '../shared/FormDialog.vue'
import Notice from '../shared/Notice.vue'

type Details = components['schemas']['ScimClientsResponse']
type Client = components['schemas']['ScimClientItem']

const details = ref<Details | null>(null)
const loadError = ref<string | null>(null)
const actionError = ref<string | null>(null)
const busy = ref(false)
const name = ref('')
const pending = ref<{ action: 'rotate' | 'revoke'; client: Client } | null>(null)
const createdClientId = ref('')
const copyState = ref<'copied' | 'failed' | null>(null)
const { value: secret, masked, reveal, onClose } = useSecretReveal()

// SCIM is off by default and not advertised while it is off: the card stays
// hidden unless SCIM is enabled, or there is still a client left to revoke.
const visible = computed(
  () => loadError.value !== null || (details.value !== null && (details.value.scim_enabled || details.value.clients.length > 0)),
)
const canCreate = computed(
  () => details.value !== null && details.value.scim_enabled && details.value.is_target_organisation && details.value.can_mint,
)
const unavailableReason = computed(() => {
  if (!details.value?.scim_enabled) return 'views.SettingsSsoView.scim_disabled'
  if (!details.value.is_target_organisation) return 'views.SettingsSsoView.scim_other_organisation'
  return 'views.SettingsSsoView.scim_system_admin_only'
})

async function load(): Promise<void> {
  loadError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/admin/scim/clients')
    if (error) {
      loadError.value = formatApiError(error)
      return
    }
    details.value = data && Array.isArray(data.clients) ? data : null
  } catch (e: unknown) {
    loadError.value = formatApiError(e)
  }
}

async function run(request: () => Promise<{ error?: unknown; secret?: { client_id: string; value: string } }>): Promise<void> {
  busy.value = true
  actionError.value = null
  try {
    const result = await request()
    if (result.error) {
      actionError.value = formatApiError(result.error)
      return
    }
    if (result.secret) {
      createdClientId.value = result.secret.client_id
      reveal(result.secret.value)
    }
    await load()
  } catch (e: unknown) {
    actionError.value = formatApiError(e)
  } finally {
    busy.value = false
  }
}

async function create(): Promise<void> {
  const requested = name.value.trim()
  if (!requested) return
  await run(async () => {
    const { data, error } = await api.POST('/api/v1/admin/scim/clients', { body: { name: requested } })
    if (error || !data) return { error }
    name.value = ''
    return { secret: { client_id: data.client.client_id, value: data.client_secret } }
  })
}

function ask(action: 'rotate' | 'revoke', client: Client): void {
  pending.value = { action, client }
}

async function confirmPending(): Promise<void> {
  const target = pending.value
  if (!target) return
  const path = { client_row_id: target.client.id }
  await run(async () => {
    if (target.action === 'revoke') {
      const { error } = await api.DELETE('/api/v1/admin/scim/clients/{client_row_id}', { params: { path } })
      return { error }
    }
    const { data, error } = await api.POST('/api/v1/admin/scim/clients/{client_row_id}/rotate', { params: { path } })
    if (error || !data) return { error }
    return { secret: { client_id: data.client.client_id, value: data.client_secret } }
  })
  pending.value = null
}

async function copySecret(): Promise<void> {
  try {
    await navigator.clipboard.writeText(secret.value)
    copyState.value = 'copied'
  } catch {
    // No clipboard outside a secure context: say so, the value is on screen.
    copyState.value = 'failed'
  }
}

function dismissSecret(): void {
  createdClientId.value = ''
  copyState.value = null
  onClose()
}

void load()
</script>
