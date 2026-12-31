<template>
  <section v-if="visible" class="page-wide mt-4" data-testid="directory-check-panel">
    <DataCard
      variant="bordered"
      padding="md"
      heading-level="h2"
      :title="$t('components.DirectoryCheckPanel.title')"
      :description="$t('components.DirectoryCheckPanel.report_only_note')"
    >
      <div v-if="loadError" data-testid="directory-check-load-error">
        <ErrorAlert :message="loadError" :on-retry="load" />
      </div>

      <template v-else-if="loaded">
        <CardHeader
          heading-level="h3"
          :title="$t('components.DirectoryCheckPanel.connection_heading')"
          header-class="mb-0!"
        />

        <BaseCard
          v-if="configuredConnection"
          padding="sm"
          class="mt-2 text-sm"
          data-testid="directory-check-connection-summary"
        >
          <dl class="grid gap-2 sm:grid-cols-2">
            <div>
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.provider') }}</dt>
              <dd>{{ providerLabel(configuredConnection.provider) }}</dd>
            </div>
            <div v-if="configuredConnection.provider === 'entra'">
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.tenant_id') }}</dt>
              <dd class="font-mono break-all">{{ configuredConnection.tenant_id }}</dd>
            </div>
            <div v-else>
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.domain') }}</dt>
              <dd class="font-mono break-all">{{ configuredConnection.domain }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.client_id') }}</dt>
              <dd class="font-mono break-all">{{ configuredConnection.client_id }}</dd>
            </div>
            <div v-if="configuredConnection.key_id">
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.key_id') }}</dt>
              <dd class="font-mono break-all">{{ configuredConnection.key_id }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.match_attribute') }}</dt>
              <dd>{{ matchAttributeLabel(configuredConnection.match_attribute) }}</dd>
            </div>
          </dl>
        </BaseCard>
        <p v-else class="mt-1 text-sm text-muted-foreground">
          {{ $t('components.DirectoryCheckPanel.not_connected') }}
        </p>

        <div v-if="connectionError" class="mt-3" data-testid="directory-check-connection-error">
          <ErrorAlert :message="connectionError" compact />
        </div>
        <Notice
          v-if="connectionFlash"
          variant="success"
          :icon="false"
          live="polite"
          padding="sm"
          class="mt-3 text-sm"
        >
          {{ connectionFlash }}
        </Notice>

        <div class="mt-4 space-y-3">
          <div class="grid gap-3 sm:grid-cols-2">
            <div>
              <label for="directory-check-provider" class="mb-1 block text-sm font-medium">
                {{ $t('components.DirectoryCheckPanel.provider') }}
              </label>
              <AppSelect
                input-id="directory-check-provider"
                :aria-label="$t('components.DirectoryCheckPanel.provider')"
                :model-value="form.provider"
                :options="providerOptions"
                option-label="label"
                option-value="value"
                append-to="body"
                data-testid="directory-check-provider"
                class="w-full"
                @update:model-value="onProviderSelected"
              />
            </div>

            <div v-if="form.provider === 'okta'">
              <Field
                id="directory-check-domain"
                :label="$t('components.DirectoryCheckPanel.domain')"
                :help="$t('components.DirectoryCheckPanel.domain_help')"
              >
                <Input
                  v-model="form.domain"
                  :aria-label="$t('components.DirectoryCheckPanel.domain')"
                  type="text"
                  autocomplete="off"
                  data-testid="directory-check-domain"
                  class="w-full"
                />
              </Field>
            </div>
            <div v-else>
              <Field
                id="directory-check-tenant-id"
                :label="$t('components.DirectoryCheckPanel.tenant_id')"
                :help="$t('components.DirectoryCheckPanel.tenant_id_help')"
              >
                <Input
                  v-model="form.tenant_id"
                  :aria-label="$t('components.DirectoryCheckPanel.tenant_id')"
                  type="text"
                  autocomplete="off"
                  data-testid="directory-check-tenant-id"
                  class="w-full"
                />
              </Field>
            </div>

            <Field id="directory-check-client-id" :label="$t('components.DirectoryCheckPanel.client_id')">
              <Input
                v-model="form.client_id"
                :aria-label="$t('components.DirectoryCheckPanel.client_id')"
                type="text"
                autocomplete="off"
                data-testid="directory-check-client-id"
                class="w-full"
              />
            </Field>

            <div v-if="form.provider === 'okta'">
              <Field
                id="directory-check-key-id"
                :label="$t('components.DirectoryCheckPanel.key_id')"
                :help="$t('components.DirectoryCheckPanel.key_id_help')"
              >
                <Input
                  v-model="form.key_id"
                  :aria-label="$t('components.DirectoryCheckPanel.key_id')"
                  type="text"
                  autocomplete="off"
                  data-testid="directory-check-key-id"
                  class="w-full"
                />
              </Field>
            </div>
            <div v-else>
              <label for="directory-check-match-attribute" class="mb-1 block text-sm font-medium">
                {{ $t('components.DirectoryCheckPanel.match_attribute') }}
              </label>
              <AppSelect
                input-id="directory-check-match-attribute"
                :aria-label="$t('components.DirectoryCheckPanel.match_attribute')"
                :model-value="form.match_attribute"
                :options="matchAttributeOptions"
                option-label="label"
                option-value="value"
                append-to="body"
                data-testid="directory-check-match-attribute"
                class="w-full"
                @update:model-value="onMatchAttributeSelected"
              />
            </div>

            <Field
              id="directory-check-credential"
              :label="credentialLabel"
              :help="credentialHelp"
            >
              <Input
                v-model="form.credential"
                :aria-label="credentialLabel"
                type="password"
                autocomplete="off"
                :placeholder="configuredConnection ? $t('components.DirectoryCheckPanel.credential_keep_placeholder') : ''"
                data-testid="directory-check-credential"
                class="w-full"
              />
            </Field>
          </div>

          <div class="flex flex-wrap gap-2">
            <Button
              type="button"
              data-testid="directory-check-save"
              :loading="saving"
              :disabled="deleting"
              @click="saveConnection"
            >
              {{ configuredConnection ? $t('components.DirectoryCheckPanel.update_connection') : $t('components.DirectoryCheckPanel.save_connection') }}
            </Button>
            <Button
              v-if="configuredConnection"
              type="button"
              variant="danger"
              data-testid="directory-check-delete"
              :disabled="saving || deleting"
              @click="showDeleteConfirm = true"
            >
              {{ $t('components.DirectoryCheckPanel.delete_connection') }}
            </Button>
          </div>
        </div>

        <CardHeader
          heading-level="h3"
          class="mt-6"
          :title="$t('components.DirectoryCheckPanel.group_links_heading')"
          :description="$t('components.DirectoryCheckPanel.group_links_help')"
          header-class="mb-0!"
        />

        <div v-if="linksError" class="mt-3" data-testid="directory-check-links-error">
          <ErrorAlert :message="linksError" compact />
        </div>
        <Notice
          v-if="linksFlash"
          variant="success"
          :icon="false"
          live="polite"
          padding="sm"
          class="mt-3 text-sm"
        >
          {{ linksFlash }}
        </Notice>

        <ul v-if="draftLinks.length > 0" class="mt-3 space-y-2" data-testid="directory-check-links">
          <li
            v-for="(link, index) in draftLinks"
            :key="`${link.team_id}-${link.group_id}-${index}`"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border px-3 py-2 text-sm"
            data-testid="directory-check-link-row"
          >
            <span>
              <span class="font-medium">{{ teamLabel(link.team_id) }}</span>
              <span class="text-muted-foreground" aria-hidden="true"> → </span>
              <span class="font-mono">{{ link.group_id }}</span>
            </span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              :aria-label="$t('components.DirectoryCheckPanel.remove_link_named', { team: teamLabel(link.team_id), group: link.group_id })"
              data-testid="directory-check-link-remove"
              @click="removeDraftLink(index)"
            >
              {{ $t('components.DirectoryCheckPanel.remove_link') }}
            </Button>
          </li>
        </ul>
        <p v-else class="mt-3 text-sm text-muted-foreground">
          {{ $t('components.DirectoryCheckPanel.no_links') }}
        </p>

        <div class="mt-3 grid gap-2 sm:grid-cols-3">
          <div v-if="teams.length > 0">
            <label for="directory-check-link-team" class="mb-1 block text-sm font-medium">
              {{ $t('components.DirectoryCheckPanel.team') }}
            </label>
            <AppSelect
              input-id="directory-check-link-team"
              :aria-label="$t('components.DirectoryCheckPanel.team')"
              :model-value="selectedTeamId"
              :options="teamOptions"
              option-label="label"
              option-value="value"
              :placeholder="$t('components.DirectoryCheckPanel.select_team')"
              append-to="body"
              data-testid="directory-check-link-team"
              class="w-full"
              @update:model-value="onTeamSelected"
            />
          </div>
          <div v-if="teams.length === 0 || teamsIncomplete">
            <Field
              id="directory-check-link-team-id"
              :label="$t('components.DirectoryCheckPanel.team_id')"
              :help="$t('components.DirectoryCheckPanel.team_id_help')"
            >
              <Input
                v-model="selectedTeamId"
                :aria-label="$t('components.DirectoryCheckPanel.team_id')"
                type="text"
                autocomplete="off"
                data-testid="directory-check-link-team-id"
                class="w-full"
              />
            </Field>
          </div>
          <Field id="directory-check-link-group-id" :label="$t('components.DirectoryCheckPanel.group_id')">
            <Input
              v-model="selectedGroupId"
              :aria-label="$t('components.DirectoryCheckPanel.group_id')"
              type="text"
              autocomplete="off"
              data-testid="directory-check-link-group-id"
              class="w-full"
            />
          </Field>
          <div class="flex items-end">
            <Button type="button" variant="secondary" data-testid="directory-check-link-add" @click="addDraftLink">
              {{ $t('components.DirectoryCheckPanel.add_link') }}
            </Button>
          </div>
        </div>

        <Button
          type="button"
          class="mt-3"
          data-testid="directory-check-links-save"
          :loading="savingLinks"
          @click="saveLinks"
        >
          {{ $t('components.DirectoryCheckPanel.save_group_links') }}
        </Button>

        <CardHeader
          heading-level="h3"
          class="mt-6"
          :title="$t('components.DirectoryCheckPanel.check_heading')"
          :description="$t('components.DirectoryCheckPanel.check_help')"
          header-class="mb-0!"
        />

        <div class="mt-3">
          <Button
            type="button"
            data-testid="directory-check-run-start"
            :loading="startingRun"
            :disabled="run?.status === 'running'"
            @click="startRun"
          >
            {{ $t('components.DirectoryCheckPanel.check_now') }}
          </Button>
        </div>

        <div v-if="runError" class="mt-3" data-testid="directory-check-run-error">
          <ErrorAlert :message="runError" compact />
        </div>

        <div v-if="run" class="mt-4 space-y-2">
          <div class="flex flex-wrap items-center gap-2 text-sm">
            <span class="text-muted-foreground">{{ $t('components.DirectoryCheckPanel.run_status_label') }}</span>
            <output class="font-medium" data-testid="directory-check-run-status">{{ statusLabel(run.status) }}</output>
          </div>

          <p
            v-if="run.error_code"
            class="text-sm text-destructive-text"
            aria-live="polite"
            data-testid="directory-check-run-error-code"
          >
            {{ errorCodeLabel(run.error_code) }}
          </p>

          <p
            v-if="run.status === 'succeeded'"
            class="text-sm text-muted-foreground"
            data-testid="directory-check-run-counts"
          >
            {{ countsText(run) }}
          </p>

          <Notice
            v-if="pollTimedOut"
            variant="info"
            live="polite"
            padding="sm"
            class="text-sm"
            data-testid="directory-check-run-slow"
          >
            {{ $t('components.DirectoryCheckPanel.still_running') }}
          </Notice>

          <Notice
            v-if="run.truncated"
            variant="warning"
            live="polite"
            padding="sm"
            class="text-sm"
            data-testid="directory-check-run-truncated"
          >
            {{ $t('components.DirectoryCheckPanel.truncated_notice') }}
          </Notice>

          <Notice
            v-if="run.status === 'succeeded' && run.findings.length === 0"
            variant="success"
            :icon="false"
            live="polite"
            padding="sm"
            class="text-sm"
            data-testid="directory-check-no-findings"
          >
            {{ $t('components.DirectoryCheckPanel.no_findings') }}
          </Notice>

          <div v-if="run.findings.length > 0" class="table-wrapper">
            <table class="w-full text-sm">
              <thead>
                <tr>
                  <th class="table-header">{{ $t('components.DirectoryCheckPanel.finding_col') }}</th>
                  <th class="table-header">{{ $t('components.DirectoryCheckPanel.team') }}</th>
                  <th class="table-header">{{ $t('components.DirectoryCheckPanel.person_col') }}</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="(finding, index) in run.findings"
                  :key="`${finding.type}-${finding.team_id}-${finding.account_id}-${index}`"
                  data-testid="directory-check-finding"
                >
                  <td class="table-cell">{{ findingTypeLabel(finding.type) }}</td>
                  <td class="table-cell">{{ teamNameOfFinding(finding) }}</td>
                  <td class="table-cell">{{ personLabel(finding) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </template>
    </DataCard>

    <FormDialog
      v-model:open="showDeleteConfirm"
      :title="$t('components.DirectoryCheckPanel.delete_confirm_title')"
      :description="$t('components.DirectoryCheckPanel.delete_confirm_description')"
      :confirm-text="$t('components.DirectoryCheckPanel.delete_connection')"
      confirm-severity="danger"
      cancel-test-id="directory-check-delete-cancel"
      confirm-test-id="directory-check-delete-confirm"
      @confirm="deleteConnection"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api, type components } from '../lib/api/client'
import { formatApiError, isFeatureRequiredProblem } from '../lib/api/formatError'
import AppSelect from './shared/AppSelect.vue'
import ErrorAlert from './shared/ErrorAlert.vue'
import FormDialog from './shared/FormDialog.vue'
import Notice from './shared/Notice.vue'
import BaseCard from './ui/BaseCard.vue'
import Button from './ui/Button.vue'
import CardHeader from './ui/CardHeader.vue'
import DataCard from './ui/DataCard.vue'
import Field from './ui/Field.vue'
import Input from './ui/Input.vue'

type ConnectionResponse = components['schemas']['DirectoryConnectionResponse']
type ConnectionRequest = components['schemas']['DirectoryConnectionRequest']
type GroupLink = components['schemas']['DirectoryGroupLinkItem']
type RunResponse = components['schemas']['DirectoryCheckRunResponse']
type Finding = components['schemas']['DirectoryFinding']
type Team = components['schemas']['TeamResponse']
type Provider = 'okta' | 'entra'
type MatchAttribute = 'id' | 'mail_nickname'

interface ApiResult<T> {
  data?: T
  error?: unknown
  response?: { status?: number }
}

const POLL_INTERVAL_MS = 3000
const MAX_POLL_ATTEMPTS = 40
const MAX_GROUP_LINKS = 200
const GROUP_ID_PATTERN = /^[A-Za-z0-9-]{1,100}$/
const TEAM_PAGE_SIZE = 100
const MAX_TEAM_PAGES = 20

const { t, te } = useI18n()

const loaded = ref(false)
const available = ref(true)
const loadError = ref('')

const connection = ref<ConnectionResponse | null>(null)
const teams = ref<Team[]>([])
const teamsIncomplete = ref(false)
const draftLinks = ref<GroupLink[]>([])
const run = ref<RunResponse | null>(null)

const form = reactive({
  provider: 'okta' as Provider,
  domain: '',
  tenant_id: '',
  client_id: '',
  key_id: '',
  match_attribute: 'id' as MatchAttribute,
  credential: '',
})

const selectedTeamId = ref('')
const selectedGroupId = ref('')

const saving = ref(false)
const deleting = ref(false)
const savingLinks = ref(false)
const startingRun = ref(false)
const showDeleteConfirm = ref(false)

const connectionError = ref('')
const connectionFlash = ref('')
const linksError = ref('')
const linksFlash = ref('')
const runError = ref('')
const pollTimedOut = ref(false)

let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollAttempts = 0
let disposed = false

const visible = computed(() => available.value && (loaded.value || loadError.value !== ''))
const configuredConnection = computed(() => (connection.value?.configured ? connection.value : null))

const providerOptions = computed(() => [
  { value: 'okta', label: t('components.DirectoryCheckPanel.providers.okta') },
  { value: 'entra', label: t('components.DirectoryCheckPanel.providers.entra') },
])
const matchAttributeOptions = computed(() => [
  { value: 'id', label: t('components.DirectoryCheckPanel.matchAttributes.id') },
  { value: 'mail_nickname', label: t('components.DirectoryCheckPanel.matchAttributes.mail_nickname') },
])
const teamOptions = computed(() => teams.value.map(team => ({ value: team.id, label: team.name })))
const credentialLabel = computed(() =>
  t(form.provider === 'entra'
    ? 'components.DirectoryCheckPanel.credential_client_secret'
    : 'components.DirectoryCheckPanel.credential_private_key'),
)
const credentialHelp = computed(() =>
  t(configuredConnection.value
    ? 'components.DirectoryCheckPanel.credential_help_configured'
    : 'components.DirectoryCheckPanel.credential_help_new'),
)

function isUnavailable(res: ApiResult<unknown>): boolean {
  if (isFeatureRequiredProblem(res.error, res.response)) return true
  if (res.response?.status === 403) return true
  const error = res.error as { status?: unknown } | undefined
  return error?.status === 403
}

function applyConnectionForm(conn: ConnectionResponse | null) {
  form.provider = conn?.provider === 'entra' ? 'entra' : 'okta'
  form.domain = conn?.domain ?? ''
  form.tenant_id = conn?.tenant_id ?? ''
  form.client_id = conn?.client_id ?? ''
  form.key_id = conn?.key_id ?? ''
  form.match_attribute = conn?.match_attribute === 'mail_nickname' ? 'mail_nickname' : 'id'
  form.credential = ''
}

async function fetchAllTeams(): Promise<{ items: Team[]; incomplete: boolean }> {
  const items: Team[] = []
  try {
    for (let page = 1; page <= MAX_TEAM_PAGES; page += 1) {
      const res = await api.GET('/api/v1/teams', {
        params: { query: { page, page_size: TEAM_PAGE_SIZE } },
      })
      if (res.error || !res.data) return { items, incomplete: true }
      const pageItems = res.data.items ?? []
      items.push(...pageItems)
      const total = res.data.total ?? pageItems.length
      const pageSize = res.data.page_size ?? TEAM_PAGE_SIZE
      if (pageItems.length === 0 || items.length >= total || pageItems.length < pageSize) {
        return { items, incomplete: items.length < total }
      }
    }
    return { items, incomplete: true }
  } catch {
    return { items, incomplete: true }
  }
}

async function load() {
  loadError.value = ''
  try {
    const [connectionRes, linksRes, latestRes, teamsResult] = await Promise.all([
      api.GET('/api/v1/admin/directory-check/connection'),
      api.GET('/api/v1/admin/directory-check/group-links'),
      api.GET('/api/v1/admin/directory-check/runs/latest'),
      fetchAllTeams(),
    ])
    if ([connectionRes, linksRes, latestRes].some(isUnavailable)) {
      available.value = false
      return
    }
    available.value = true
    const failure = [connectionRes, linksRes, latestRes].find(res => res.error)?.error
    if (failure) {
      loadError.value = formatApiError(failure)
      return
    }
    connection.value = connectionRes.data ?? null
    applyConnectionForm(connection.value)
    draftLinks.value = linksRes.data?.items ?? []
    teams.value = teamsResult.items
    teamsIncomplete.value = teamsResult.incomplete
    run.value = latestRes.data?.run ?? null
    if (run.value?.status === 'running') {
      pollAttempts = 0
      schedulePoll()
    }
  } catch (err) {
    loadError.value = formatApiError(err)
  } finally {
    loaded.value = true
  }
}

function buildConnectionRequest(): ConnectionRequest | null {
  const clientId = form.client_id.trim()
  if (!clientId) {
    connectionError.value = t('components.DirectoryCheckPanel.client_id_required')
    return null
  }
  if (form.provider === 'okta' && !form.domain.trim()) {
    connectionError.value = t('components.DirectoryCheckPanel.domain_required')
    return null
  }
  if (form.provider === 'entra' && !form.tenant_id.trim()) {
    connectionError.value = t('components.DirectoryCheckPanel.tenant_id_required')
    return null
  }
  const credential = form.credential.trim()
  if (!configuredConnection.value && !credential) {
    connectionError.value = t('components.DirectoryCheckPanel.credential_required')
    return null
  }
  const body: ConnectionRequest = form.provider === 'entra'
    ? {
        provider: 'entra',
        tenant_id: form.tenant_id.trim(),
        client_id: clientId,
        match_attribute: form.match_attribute,
      }
    : {
        provider: 'okta',
        domain: form.domain.trim(),
        client_id: clientId,
        key_id: form.key_id.trim() || null,
        match_attribute: 'id',
      }
  if (credential) body.credential = credential
  return body
}

async function saveConnection() {
  connectionError.value = ''
  connectionFlash.value = ''
  const body = buildConnectionRequest()
  if (!body) return
  const previousProvider = configuredConnection.value?.provider ?? null
  saving.value = true
  try {
    const res = await api.PUT('/api/v1/admin/directory-check/connection', { body })
    if (res.error) {
      connectionError.value = formatApiError(res.error)
      return
    }
    if (!res.data) {
      connectionError.value = t('components.DirectoryCheckPanel.connection_save_failed')
      return
    }
    connection.value = res.data
    applyConnectionForm(res.data)
    if (previousProvider && previousProvider !== res.data.provider) {
      draftLinks.value = []
      linksError.value = ''
      linksFlash.value = ''
      selectedTeamId.value = ''
      selectedGroupId.value = ''
    }
    connectionFlash.value = t('components.DirectoryCheckPanel.connection_saved')
  } catch (err) {
    connectionError.value = formatApiError(err)
  } finally {
    saving.value = false
  }
}

async function deleteConnection() {
  showDeleteConfirm.value = false
  connectionError.value = ''
  connectionFlash.value = ''
  deleting.value = true
  try {
    const res = await api.DELETE('/api/v1/admin/directory-check/connection')
    if (res.error) {
      connectionError.value = formatApiError(res.error)
      return
    }
    connection.value = null
    applyConnectionForm(null)
    draftLinks.value = []
    connectionFlash.value = t('components.DirectoryCheckPanel.connection_deleted')
  } catch (err) {
    connectionError.value = formatApiError(err)
  } finally {
    deleting.value = false
  }
}

function onProviderSelected(value: unknown) {
  form.provider = value === 'entra' ? 'entra' : 'okta'
}

function onMatchAttributeSelected(value: unknown) {
  form.match_attribute = value === 'mail_nickname' ? 'mail_nickname' : 'id'
}

function onTeamSelected(value: unknown) {
  selectedTeamId.value = typeof value === 'string' ? value : ''
}

function teamLabel(teamId: string): string {
  return teams.value.find(team => team.id === teamId)?.name ?? teamId
}

function addDraftLink() {
  linksError.value = ''
  linksFlash.value = ''
  const teamId = selectedTeamId.value.trim()
  const groupId = selectedGroupId.value.trim()
  if (!teamId) {
    linksError.value = t('components.DirectoryCheckPanel.team_required')
    return
  }
  if (!GROUP_ID_PATTERN.test(groupId)) {
    linksError.value = t('components.DirectoryCheckPanel.group_id_invalid')
    return
  }
  if (draftLinks.value.length >= MAX_GROUP_LINKS) {
    linksError.value = t('components.DirectoryCheckPanel.link_limit_reached', { max: MAX_GROUP_LINKS })
    return
  }
  if (draftLinks.value.some(link => link.team_id === teamId && link.group_id === groupId)) {
    linksError.value = t('components.DirectoryCheckPanel.link_duplicate')
    return
  }
  draftLinks.value = [...draftLinks.value, { team_id: teamId, group_id: groupId }]
  selectedGroupId.value = ''
}

function removeDraftLink(index: number) {
  draftLinks.value = draftLinks.value.filter((_, position) => position !== index)
}

async function saveLinks() {
  linksError.value = ''
  linksFlash.value = ''
  savingLinks.value = true
  try {
    const res = await api.PUT('/api/v1/admin/directory-check/group-links', {
      body: { items: draftLinks.value.map(link => ({ team_id: link.team_id, group_id: link.group_id })) },
    })
    if (res.error) {
      linksError.value = formatApiError(res.error)
      return
    }
    const items = res.data?.items
    if (!items) {
      linksError.value = t('components.DirectoryCheckPanel.links_save_failed')
      return
    }
    draftLinks.value = items
    linksFlash.value = t('components.DirectoryCheckPanel.links_saved')
  } catch (err) {
    linksError.value = formatApiError(err)
  } finally {
    savingLinks.value = false
  }
}

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function schedulePoll() {
  if (disposed) return
  pollTimer = setTimeout(() => { void pollLatest() }, POLL_INTERVAL_MS)
}

async function pollLatest() {
  pollTimer = null
  pollAttempts += 1
  try {
    const res = await api.GET('/api/v1/admin/directory-check/runs/latest')
    if (res.error) {
      runError.value = formatApiError(res.error)
      return
    }
    const latest = res.data?.run
    if (latest) run.value = latest
    if (run.value?.status === 'running') {
      if (pollAttempts >= MAX_POLL_ATTEMPTS) {
        pollTimedOut.value = true
        return
      }
      schedulePoll()
    }
  } catch (err) {
    runError.value = formatApiError(err)
  }
}

async function startRun() {
  runError.value = ''
  pollTimedOut.value = false
  stopPolling()
  pollAttempts = 0
  startingRun.value = true
  try {
    const res = await api.POST('/api/v1/admin/directory-check/runs')
    if (res.error) {
      runError.value = formatApiError(res.error)
      return
    }
    if (!res.data) {
      runError.value = t('components.DirectoryCheckPanel.run_start_failed')
      return
    }
    run.value = res.data
    if (res.data.status === 'running') schedulePoll()
  } catch (err) {
    runError.value = formatApiError(err)
  } finally {
    startingRun.value = false
  }
}

function providerLabel(provider: string | null | undefined): string {
  return provider === 'entra'
    ? t('components.DirectoryCheckPanel.providers.entra')
    : t('components.DirectoryCheckPanel.providers.okta')
}

function matchAttributeLabel(attribute: string | null | undefined): string {
  return attribute === 'mail_nickname'
    ? t('components.DirectoryCheckPanel.matchAttributes.mail_nickname')
    : t('components.DirectoryCheckPanel.matchAttributes.id')
}

function statusLabel(status: RunResponse['status']): string {
  return t(`components.DirectoryCheckPanel.runStatuses.${status}`)
}

function findingTypeLabel(type: Finding['type']): string {
  return t(`components.DirectoryCheckPanel.findingTypes.${type}`)
}

function errorCodeLabel(code: string): string {
  const key = `components.DirectoryCheckPanel.errorCodes.${code}`
  return te(key) ? t(key) : t('components.DirectoryCheckPanel.errorCodes.unknown', { code })
}

function countsText(current: RunResponse): string {
  return t('components.DirectoryCheckPanel.counts_summary', {
    accounts: current.counts.accounts_checked ?? 0,
    teams: current.counts.teams_checked ?? 0,
    directoryUsers: current.counts.directory_users ?? 0,
    findings: current.counts.total ?? 0,
  })
}

function teamNameOfFinding(finding: Finding): string {
  if (finding.team_name) return finding.team_name
  return finding.team_id ?? '—'
}

function personLabel(finding: Finding): string {
  const named = [finding.display_name, finding.email].filter(Boolean).join(' · ')
  if (named) return named
  return finding.directory_user_id ?? finding.account_id ?? '—'
}

onMounted(() => { void load() })

onBeforeUnmount(() => {
  disposed = true
  stopPolling()
})
</script>
