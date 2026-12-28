<template>
  <section class="space-y-4" data-testid="first-run-wizard-source-forge">
    <fieldset class="space-y-2">
      <legend class="text-sm font-medium">{{ $t('components.onboarding.OnboardingSourceStep.provider_label') }}</legend>
      <RadioGroup
        v-model="provider"
        :options="providerOptions"
        :aria-label="$t('components.onboarding.OnboardingSourceStep.provider_label')"
        class="grid gap-2 sm:grid-cols-2"
        data-testid="first-run-wizard-source-provider"
        option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-card p-3 text-left text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
        selected-class="border-primary bg-primary/5 ring-1 ring-primary"
        control-class="accent-primary"
        label-class="font-medium"
        description-class="text-xs text-muted-foreground"
      />
    </fieldset>

    <div
      class="space-y-1 rounded-lg border border-border bg-muted/30 px-3 py-2"
      data-testid="first-run-wizard-source-scopes"
    >
      <p class="text-xs font-medium">{{ $t('components.onboarding.OnboardingSourceStep.scope.heading') }}</p>
      <ul class="flex flex-wrap gap-1.5">
        <li
          v-for="scope in jobScopes"
          :key="scope"
          class="rounded-full bg-primary/10 px-2 py-0.5 text-xs text-primary-text"
          data-testid="first-run-wizard-source-scope"
        >
          {{ scopeLabel(scope) }}
        </li>
      </ul>
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.OnboardingSourceStep.scope.note') }}</p>
    </div>

    <ErrorAlert
      v-if="connectorsError"
      :message="$t('components.onboarding.OnboardingSourceStep.connection.connectors_error')"
      :on-retry="loadConnectors"
      retry-test-id="first-run-wizard-source-connectors-retry"
      compact
      data-testid="first-run-wizard-source-connectors-error"
    />

    <p
      v-else-if="connectorsLoading"
      class="text-sm text-muted-foreground"
      aria-live="polite"
      data-testid="first-run-wizard-source-connectors-loading"
    >
      {{ $t('components.onboarding.OnboardingSourceStep.connection.connectors_loading') }}
    </p>

    <template v-else>
      <fieldset v-if="existingForProvider.length > 0" class="space-y-2">
        <legend class="text-sm font-medium">{{ $t('components.onboarding.OnboardingSourceStep.connection.choice_label') }}</legend>
        <RadioGroup
          :model-value="connectorChoice"
          :options="connectorChoiceOptions"
          :aria-label="$t('components.onboarding.OnboardingSourceStep.connection.choice_label')"
          class="space-y-2"
          data-testid="first-run-wizard-source-connector-choice"
          option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-card p-3 text-left text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
          selected-class="border-primary bg-primary/5 ring-1 ring-primary"
          control-class="accent-primary"
          label-class="font-medium"
          description-class="text-xs text-muted-foreground"
          @update:model-value="chooseConnector"
        />
      </fieldset>

      <p
        v-if="connectionState === 'testing'"
        class="text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="first-run-wizard-source-connection-testing"
      >
        {{ $t('components.onboarding.OnboardingSourceStep.connection.testing') }}
      </p>

      <ErrorAlert
        v-else-if="connectionState === 'error' && connectionError"
        :message="errorMessage(connectionError)"
        :on-retry="retryConnection"
        retry-test-id="first-run-wizard-source-connection-retry"
        compact
        data-testid="first-run-wizard-source-connection-error"
      >
        <template #actions>
          <Button
            type="button"
            variant="plain"
            size="sm"
            class="min-h-11"
            data-testid="first-run-wizard-source-connection-change"
            @click="chooseNewConnection"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.connection.choose_another') }}
          </Button>
        </template>
      </ErrorAlert>

      <Notice
        v-else-if="connectedConnector"
        variant="success"
        :icon="false"
        live="polite"
        padding="sm"
        data-testid="first-run-wizard-source-connection-ok"
      >
        {{ $t('components.onboarding.OnboardingSourceStep.connection.connected', { name: connectedConnector.connectorName, provider: providerLabel }) }}
      </Notice>

      <ErrorAlert
        v-if="roleRefused"
        :message="$t('components.onboarding.OnboardingSourceStep.connection.ask_admin')"
        :retryable="false"
        compact
        data-testid="first-run-wizard-source-ask-admin"
      >
        <template #actions>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            class="min-h-11"
            data-testid="first-run-wizard-source-ask-admin-retry"
            @click="roleRefused = false"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.connection.ask_admin_retry') }}
          </Button>
        </template>
      </ErrorAlert>

      <form
        v-if="connectorChoice === 'new' && !roleRefused"
        class="space-y-3"
        data-testid="first-run-wizard-source-connect-form"
        @submit.prevent="connectNew"
      >
        <div class="space-y-1">
          <label for="first-run-wizard-source-token" class="block text-sm font-medium">
            {{ $t('components.onboarding.OnboardingSourceStep.connection.token_label', { provider: providerLabel }) }}
          </label>
          <Input
            id="first-run-wizard-source-token"
            v-model="token"
            type="password"
            autocomplete="off"
            class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :aria-describedby="'first-run-wizard-source-token-help'"
            :placeholder="$t('components.onboarding.OnboardingSourceStep.connection.token_placeholder')"
            data-testid="first-run-wizard-source-token"
          />
          <p id="first-run-wizard-source-token-help" class="text-xs text-muted-foreground">
            {{ $t('components.onboarding.OnboardingSourceStep.connection.token_help') }}
          </p>
        </div>

        <div v-if="showBaseUrl" class="space-y-1">
          <label for="first-run-wizard-source-base-url" class="block text-sm font-medium">
            {{ $t('components.onboarding.OnboardingSourceStep.connection.base_url_label') }}
          </label>
          <Input
            id="first-run-wizard-source-base-url"
            v-model="baseUrl"
            type="url"
            inputmode="url"
            class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="baseUrlPlaceholder"
            data-testid="first-run-wizard-source-base-url"
          />
          <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.OnboardingSourceStep.connection.base_url_help') }}</p>
        </div>

        <div v-if="showOrganization" class="space-y-1">
          <label for="first-run-wizard-source-organization" class="block text-sm font-medium">
            {{ $t('components.onboarding.OnboardingSourceStep.connection.organization_label') }}
          </label>
          <Input
            id="first-run-wizard-source-organization"
            v-model="organization"
            type="text"
            class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('components.onboarding.OnboardingSourceStep.connection.organization_placeholder')"
            data-testid="first-run-wizard-source-organization"
          />
        </div>

        <Notice
          variant="info"
          :icon="false"
          padding="sm"
          data-testid="first-run-wizard-source-org-disclosure"
        >
          {{ $t('components.onboarding.OnboardingSourceStep.connection.org_disclosure', { name: connectName }) }}
        </Notice>

        <ErrorAlert
          v-if="connectError"
          :message="errorMessage(connectError)"
          :on-retry="retryNewConnection"
          retry-test-id="first-run-wizard-source-connect-retry"
          compact
          data-testid="first-run-wizard-source-connect-error"
        />

        <Button
          type="submit"
          :disabled="!canConnect"
          :loading="connectSaving"
          class="min-h-11"
          data-testid="first-run-wizard-source-connect"
        >
          {{ connectSaving ? $t('components.onboarding.OnboardingSourceStep.connection.connecting') : $t('components.onboarding.OnboardingSourceStep.connection.connect') }}
        </Button>
      </form>
    </template>
  </section>
</template>

<script setup lang="ts">
/**
 * Guided forge connection for the onboarding Source step.
 *
 * Uses the existing connector create/list/health routes and the shared
 * code-source descriptor so it never reimplements connector or capability
 * logic. An existing org-visible connector is only reused after an explicit
 * choice; the credential connection test runs before the source is reported
 * connected; a role refusal shows a secret-free ask-admin state. Tokens stay
 * only in the credential input until a connection succeeds (or the role is
 * refused / the component unmounts).
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '@/lib/api/client'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Input from '../ui/Input.vue'
import Notice from '../shared/Notice.vue'
import {
  CODE_SOURCE_PROVIDER_IDS,
  DEFAULT_CODE_SOURCE_PROVIDER,
  classifyHealthFailure,
  classifySourceError,
  isCodeSourceProviderId,
  scopesForGoal,
  type CodeSourceProviderId,
  type OnboardingForgeSourceSelection,
  type SourceConnectedEvent,
  type SourceErrorKind,
} from '../../composables/onboardingSourceSelection'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

interface ConnectorItem {
  id: string
  name: string
  connectorTypeId: string
}

const props = withDefaults(defineProps<{
  goal?: FirstRunGoal
  initialSelection?: OnboardingForgeSourceSelection | null
}>(), {
  goal: 'find_bug',
  initialSelection: null,
})

const emit = defineEmits<{
  (e: 'connected', payload: SourceConnectedEvent | null): void
}>()

const { t } = useI18n()

const initialProvider = props.initialSelection && isCodeSourceProviderId(props.initialSelection.provider)
  ? props.initialSelection.provider
  : DEFAULT_CODE_SOURCE_PROVIDER

const provider = ref<CodeSourceProviderId>(initialProvider)
const connectors = ref<ConnectorItem[]>([])
const connectorsLoading = ref(false)
const connectorsError = ref(false)
const connectorChoice = ref<string>('new')

const token = ref('')
const baseUrl = ref('')
const organization = ref('')
const connectSaving = ref(false)
const connectError = ref<SourceErrorKind | null>(null)
const roleRefused = ref(false)

const connectionState = ref<'idle' | 'testing' | 'connected' | 'error'>('idle')
const connectionError = ref<SourceErrorKind | null>(null)
const connectedConnector = ref<SourceConnectedEvent | null>(null)

let requestToken = 0
let pendingInitialConnectorId = props.initialSelection?.connectorId ?? null

const providerLabel = computed(() => t(`components.onboarding.OnboardingSourceStep.providers.${provider.value}`))
const jobScopes = computed(() => scopesForGoal(props.goal))
const repositoryNounLower = computed(() => (
  provider.value === 'gitlab'
    ? t('components.onboarding.OnboardingSourceStep.terminology.project').toLowerCase()
    : t('components.onboarding.OnboardingSourceStep.terminology.repository').toLowerCase()
))
const pullRequestNounLower = computed(() => (
  provider.value === 'gitlab'
    ? t('components.onboarding.OnboardingSourceStep.terminology.merge_request').toLowerCase()
    : t('components.onboarding.OnboardingSourceStep.terminology.pull_request').toLowerCase()
))
const reviewNounLower = computed(() => (
  provider.value === 'gitlab' || provider.value === 'azure_repos'
    ? t('components.onboarding.OnboardingSourceStep.terminology.approval').toLowerCase()
    : t('components.onboarding.OnboardingSourceStep.terminology.review').toLowerCase()
))

const providerOptions = computed<RadioOption<CodeSourceProviderId>[]>(() =>
  CODE_SOURCE_PROVIDER_IDS.map(id => ({
    value: id,
    label: t(`components.onboarding.OnboardingSourceStep.providers.${id}`),
    description: t(`components.onboarding.OnboardingSourceStep.providers.${id}_hint`),
    testid: `first-run-wizard-source-provider-${id}`,
  })),
)

const existingForProvider = computed(() =>
  connectors.value.filter(item => item.connectorTypeId === provider.value),
)

const connectorChoiceOptions = computed<RadioOption<string>[]>(() => {
  const existing: RadioOption<string>[] = existingForProvider.value.map(item => ({
    value: `existing:${item.id}`,
    label: t('components.onboarding.OnboardingSourceStep.connection.existing_option', { name: item.name }),
    description: t('components.onboarding.OnboardingSourceStep.connection.existing_option_description', { provider: providerLabel.value }),
    testid: 'first-run-wizard-source-connector-existing',
  }))
  return [
    ...existing,
    {
      value: 'new',
      label: t('components.onboarding.OnboardingSourceStep.connection.new_option', { provider: providerLabel.value }),
      description: t('components.onboarding.OnboardingSourceStep.connection.new_option_description'),
      testid: 'first-run-wizard-source-connector-new',
    },
  ]
})

const showBaseUrl = computed(() => provider.value !== 'azure_repos' && provider.value !== 'bitbucket')
const showOrganization = computed(() => provider.value === 'azure_repos')
const baseUrlPlaceholder = computed(() => {
  if (provider.value === 'github') return 'https://api.github.com'
  if (provider.value === 'gitlab') return 'https://gitlab.com/api/v4'
  return 'https://codeberg.org'
})
const connectName = computed(() =>
  t('components.onboarding.OnboardingSourceStep.connection.connector_name', { provider: providerLabel.value }),
)
const canConnect = computed(() => {
  if (connectSaving.value) return false
  if (!token.value.trim()) return false
  if (showOrganization.value && !organization.value.trim()) return false
  return true
})

watch(connectedConnector, next => emit('connected', next), { immediate: true })

function errorMessage(kind: SourceErrorKind): string {
  return t(`components.onboarding.OnboardingSourceStep.errors.${kind}`)
}

function scopeLabel(scope: string): string {
  return t(`components.onboarding.OnboardingSourceStep.scope.${scope.replace(/\./g, '_')}`, {
    repository: repositoryNounLower.value,
    pullRequest: pullRequestNounLower.value,
    review: reviewNounLower.value,
  })
}

function connectorName(id: string): string {
  return connectors.value.find(item => item.id === id)?.name ?? id
}

function clearConnected(): void {
  connectedConnector.value = null
  connectionState.value = 'idle'
  connectionError.value = null
}

function resetForProviderChange(): void {
  requestToken += 1
  connectorChoice.value = 'new'
  pendingInitialConnectorId = null
  token.value = ''
  baseUrl.value = ''
  organization.value = ''
  connectError.value = null
  roleRefused.value = false
  clearConnected()
}

async function loadConnectors(): Promise<void> {
  connectorsLoading.value = true
  connectorsError.value = false
  try {
    const { data, error } = await api.GET('/api/v1/connectors', { params: { query: { page: 1, page_size: 100 } } })
    if (error || !data) {
      connectorsError.value = true
      return
    }
    const normalised: ConnectorItem[] = []
    for (const item of data.items ?? []) {
      if (!isCodeSourceProviderId(item.connector_type_id)) continue
      if (item.has_credentials !== true) continue
      if ((item.status ?? 'active') !== 'active') continue
      if ((item.visibility ?? 'org') !== 'org') continue
      normalised.push({ id: item.id, name: item.name, connectorTypeId: item.connector_type_id })
    }
    connectors.value = normalised
    if (pendingInitialConnectorId) {
      const match = normalised.find(item => item.id === pendingInitialConnectorId)
      pendingInitialConnectorId = null
      if (match) {
        connectorChoice.value = `existing:${match.id}`
        void testConnector(match.id)
      }
    }
  } catch {
    connectorsError.value = true
  } finally {
    connectorsLoading.value = false
  }
}

function chooseConnector(value: string | number): void {
  const next = String(value)
  connectorChoice.value = next
  connectError.value = null
  roleRefused.value = false
  clearConnected()
  if (next === 'new') {
    requestToken += 1
    return
  }
  const id = next.replace(/^existing:/, '')
  void testConnector(id)
}

function chooseNewConnection(): void {
  connectorChoice.value = 'new'
  connectionError.value = null
  connectionState.value = 'idle'
  connectedConnector.value = null
}

function retryConnection(): void {
  void testConnector(connectorChoice.value.replace(/^existing:/, ''))
}

function retryNewConnection(): void {
  void connectNew()
}

async function loadDescriptor(connectorId: string, name: string, requestId: number): Promise<void> {
  try {
    const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/code-source', {
      params: { path: { connector_id: connectorId } },
    })
    if (requestId !== requestToken) return
    if (error || !data) {
      connectionState.value = 'error'
      connectionError.value = classifySourceError(error, response?.status, 'list')
      return
    }
    if (!isCodeSourceProviderId(data.provider)) {
      connectionState.value = 'error'
      connectionError.value = 'unsupported'
      return
    }
    connectionState.value = 'connected'
    connectionError.value = null
    connectedConnector.value = {
      connectorId,
      provider: data.provider,
      connectorName: name,
    }
  } catch (err: unknown) {
    if (requestId !== requestToken) return
    connectionState.value = 'error'
    connectionError.value = classifySourceError(err, undefined, 'list')
  }
}

async function testConnector(connectorId: string): Promise<void> {
  const requestId = ++requestToken
  connectionState.value = 'testing'
  connectionError.value = null
  connectedConnector.value = null
  try {
    const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/health', {
      params: { path: { connector_id: connectorId } },
    })
    if (requestId !== requestToken) return
    if (error || !data) {
      connectionState.value = 'error'
      connectionError.value = classifySourceError(error, response?.status, 'health')
      return
    }
    const failure = classifyHealthFailure(data.ok, data.detail)
    if (failure) {
      connectionState.value = 'error'
      connectionError.value = failure
      return
    }
    await loadDescriptor(connectorId, connectorName(connectorId), requestId)
  } catch (err: unknown) {
    if (requestId !== requestToken) return
    connectionState.value = 'error'
    connectionError.value = classifySourceError(err, undefined, 'health')
  }
}

function upsertConnector(item: ConnectorItem): void {
  connectors.value = [...connectors.value.filter(existing => existing.id !== item.id), item]
}

function enterAskAdmin(): void {
  token.value = ''
  connectError.value = null
  roleRefused.value = true
  clearConnected()
}

async function connectNew(): Promise<void> {
  if (!canConnect.value) return
  const requestId = ++requestToken
  const providerId = provider.value
  const credential = token.value.trim()
  connectSaving.value = true
  connectError.value = null
  roleRefused.value = false
  connectionState.value = 'idle'
  connectionError.value = null
  connectedConnector.value = null
  const config: Record<string, unknown> = {}
  if (showBaseUrl.value && baseUrl.value.trim()) config.base_url = baseUrl.value.trim()
  if (showOrganization.value) config.organization = organization.value.trim()
  try {
    const { data, error, response } = await api.POST('/api/v1/connectors', {
      body: {
        name: connectName.value,
        connector_type_id: providerId,
        credentials: credential,
        config_json: config,
        allowed_operations: [],
        visibility: 'org',
        tier: 'native',
      },
    })
    if (requestId !== requestToken) return
    if (error || !data) {
      const kind = classifySourceError(error, response?.status, 'connect')
      if (kind === 'role_refused') {
        enterAskAdmin()
        return
      }
      connectError.value = kind
      return
    }
    token.value = ''
    upsertConnector({ id: data.id, name: data.name, connectorTypeId: data.connector_type_id })
    connectorChoice.value = `existing:${data.id}`
    await testConnector(data.id)
  } catch (err: unknown) {
    if (requestId !== requestToken) return
    const kind = classifySourceError(err, undefined, 'connect')
    if (kind === 'role_refused') {
      enterAskAdmin()
      return
    }
    connectError.value = kind
  } finally {
    connectSaving.value = false
  }
}

watch(provider, () => {
  resetForProviderChange()
})

onMounted(() => {
  void loadConnectors()
})

onBeforeUnmount(() => {
  requestToken += 1
  token.value = ''
})
</script>
