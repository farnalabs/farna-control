<template>
  <div class="page-narrow">
    <PageHeader :title="$t('views.SettingsObservabilityView.observability')" :subtitle="$t('views.SettingsObservabilityView.configure_opentelemetry_export_and_langsmith_integration')" />

    <FeatureGate feature-name="observability" show-disabled>

      <Notice v-if="envOverrideActive" variant="warning" :icon="false" class="text-sm" data-testid="settings-observability-env-override">
        <p class="font-medium">{{ $t('views.SettingsObservabilityView.env_override_active') }}</p>
        <p class="mt-1">
          {{ $t('views.SettingsObservabilityView.env_override_description_prefix') }}
          <code class="rounded bg-warning/10 px-1 py-0.5 text-xs">OTEL_EXPORTER_OTLP_ENDPOINT</code>
          {{ $t('views.SettingsObservabilityView.env_override_description_mid') }}
          <strong>{{ effectiveOtlpEndpoint }}</strong>.
          {{ $t('views.SettingsObservabilityView.env_override_description_suffix') }}
        </p>
      </Notice>

      <div v-if="loading" data-testid="settings-observability-loading" class="space-y-6">
        <BaseCard padding="lg" elevation="sm" class="animate-pulse" aria-hidden="true">
          <div class="mb-4 h-5 w-40 bg-muted rounded" />
          <div class="mb-1 h-4 w-32 bg-muted rounded" />
          <div class="h-9 w-full bg-muted rounded" />
        </BaseCard>
        <BaseCard padding="lg" elevation="sm" class="animate-pulse" aria-hidden="true">
          <div class="mb-4 flex items-center justify-between">
            <div class="h-5 w-32 bg-muted rounded" />
            <div class="h-8 w-28 bg-muted rounded" />
          </div>
          <div class="h-9 w-full bg-muted rounded" />
        </BaseCard>
        <BaseCard padding="lg" elevation="sm" class="animate-pulse" aria-hidden="true">
          <div class="mb-4 h-5 w-36 bg-muted rounded" />
          <div class="mb-1 h-4 w-40 bg-muted rounded" />
          <div class="h-9 w-full bg-muted rounded" />
          <div class="mt-2 h-3 w-2/3 bg-muted rounded" />
        </BaseCard>
        <BaseCard padding="lg" elevation="sm" class="animate-pulse" aria-hidden="true">
          <div class="mb-4 h-5 w-28 bg-muted rounded" />
          <div class="flex items-center gap-3">
            <div class="h-6 w-11 rounded-full bg-muted" />
            <div class="h-4 w-48 bg-muted rounded" />
          </div>
        </BaseCard>
      </div>

      <ErrorAlert v-else-if="loadError" :message="loadError" :on-retry="loadSettings" />

      <form v-else @submit.prevent="saveSettings" class="space-y-6">
        <DataCard
          variant="bordered"
          padding="lg"
          elevation="sm"
          heading-level="h2"
          :title="$t('views.SettingsObservabilityView.otlp_endpoint')"
        >
          <Field id="settingsobservabilityview-field-3" :label="$t('views.SettingsObservabilityView.endpoint_url')">
            <Input
              v-model="otlpEndpoint"
              type="url"
              data-testid="settings-observability-otlp-endpoint"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              placeholder="https://otlp.example.com:4318"
            />
          </Field>
        </DataCard>

        <DataCard
          variant="bordered"
          padding="lg"
          elevation="sm"
          heading-level="h2"
          :title="$t('views.SettingsObservabilityView.otlp_headers')"
        >
          <template #headerActions>
            <Button v-if="canManage" size="sm" type="button" data-testid="settings-observability-add-header" @click="addHeader">
              {{ $t('views.SettingsObservabilityView.add_header') }}
            </Button>
          </template>
          <div v-if="otlpHeaders.length === 0" data-testid="settings-observability-no-headers" class="text-sm text-muted-foreground">
            {{ $t('views.SettingsObservabilityView.no_custom_headers_configured') }}
          </div>
          <div v-for="(header, index) in otlpHeaders" :key="index" class="mb-2 flex items-center gap-2">
            <Input
              v-model="header.key"
              type="text"
              :aria-label="$t('views.SettingsObservabilityView.header_name')"
              data-testid="settings-observability-header-key"
              class="flex-1 rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.SettingsObservabilityView.header_name')"
            />
            <Input
              v-model="header.value"
              type="text"
              :aria-label="$t('views.SettingsObservabilityView.header_value')"
              data-testid="settings-observability-header-value"
              class="flex-1 rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.SettingsObservabilityView.header_value')"
            />
            <Button
              v-if="canManage"
              type="button"
              variant="danger-text"
              class="rounded p-1"
              data-testid="settings-observability-remove-header"
              :aria-label="$t('views.SettingsObservabilityView.remove_header')"
              :title="$t('views.SettingsObservabilityView.remove_header')"
              @click="removeHeader(index)"
            >
              <X class="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        </DataCard>

        <DataCard
          variant="bordered"
          padding="lg"
          elevation="sm"
          heading-level="h2"
          :title="$t('views.SettingsObservabilityView.export_interval')"
        >
          <Field
            id="settingsobservabilityview-field-2"
            :label="$t('views.SettingsObservabilityView.interval_seconds')"
            :help="$t('views.SettingsObservabilityView.export_interval_description')"
          >
            <Input
              v-model.number="exportIntervalSeconds"
              type="number"
              min="1"
              data-testid="settings-observability-export-interval"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </Field>
        </DataCard>

        <DataCard
          variant="bordered"
          padding="lg"
          elevation="sm"
          heading-level="h2"
          :title="$t('views.SettingsObservabilityView.langsmith')"
        >
          <div class="space-y-4">
            <div class="flex items-center gap-3">
              <button
                type="button"
                class="relative inline-flex h-6 w-11 items-center"
                data-testid="settings-observability-langsmith-toggle"
                :aria-label="$t('views.SettingsObservabilityView.toggle_langsmith')"
                @click="langsmithEnabled = !langsmithEnabled"
              >
                <div
                  class="h-6 w-11 rounded-full transition-colors"
                  :class="langsmithEnabled ? 'bg-primary' : 'bg-input'"
                >
                  <div
                    class="h-5 w-5 translate-x-0.5 rounded-full bg-white shadow-sm transition-transform"
                    :class="langsmithEnabled ? 'translate-x-[1.375rem]' : ''"
                    style="margin-top: 2px;"
                  />
                </div>
              </button>
              <span class="text-sm font-medium">{{ $t('views.SettingsObservabilityView.enable_langsmith_tracing') }}</span>
            </div>
            <div v-if="langsmithEnabled">
              <Field id="settingsobservabilityview-field-1" :label="$t('views.SettingsObservabilityView.api_key')">
                <Textarea
                  v-model="langsmithApiKey"
                  data-testid="settings-observability-langsmith-api-key"
                  rows="3"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  :placeholder="hasLangsmithKey ? $t('views.SettingsObservabilityView.leave_blank_to_keep_existing_key') : $t('views.SettingsObservabilityView.enter_langsmith_api_key')"
                />
              </Field>
              <div class="mt-1 flex items-center gap-2">
                <button
                  type="button"
                  class="text-xs text-muted-foreground hover:text-foreground"
                  data-testid="settings-observability-toggle-key-visibility"
                  @click="showLangsmithKey = !showLangsmithKey"
                >
                  {{ showLangsmithKey ? $t('views.SettingsObservabilityView.hide') : $t('views.SettingsObservabilityView.show') }}
                </button>
                <span v-if="hasLangsmithKey && !langsmithApiKey" class="text-xs text-muted-foreground">{{ $t('views.SettingsObservabilityView.key_already_stored') }}</span>
              </div>
            </div>
          </div>
        </DataCard>

        <DataCard
          variant="bordered"
          padding="lg"
          elevation="sm"
          heading-level="h2"
          :title="$t('views.SettingsObservabilityView.agent_trace')"
        >
          <p data-testid="settings-observability-agent-trace-description" class="mb-4 text-sm text-muted-foreground">
            {{ $t('views.SettingsObservabilityView.agent_trace_description') }}
          </p>
          <div class="space-y-4">
            <div class="flex items-center gap-3">
              <ToggleSwitch
                :checked="agentTraceEnabled"
                :label="$t('views.SettingsObservabilityView.toggle_agent_trace')"
                data-testid="settings-observability-agent-trace-toggle"
                @toggle="agentTraceEnabled = $event"
              />
              <span class="text-sm font-medium">{{ $t('views.SettingsObservabilityView.enable_agent_trace') }}</span>
            </div>
            <div v-if="agentTraceEnabled" class="space-y-4">
              <Field id="settingsobservabilityview-agent-trace-provider" :label="$t('views.SettingsObservabilityView.agent_trace_provider')">
                <Input
                  :model-value="$t('views.SettingsObservabilityView.agent_trace_provider_langfuse')"
                  readonly
                  data-testid="settings-observability-agent-trace-provider"
                  :aria-label="$t('views.SettingsObservabilityView.agent_trace_provider')"
                  class="w-full rounded-lg border border-input bg-muted px-3 py-2 text-sm"
                />
              </Field>
              <Field id="settingsobservabilityview-agent-trace-host" :label="$t('views.SettingsObservabilityView.agent_trace_host')">
                <Input v-model="agentTraceHost" type="url" data-testid="settings-observability-agent-trace-host" class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
              </Field>
              <Field id="settingsobservabilityview-agent-trace-project-id" :label="$t('views.SettingsObservabilityView.agent_trace_project_id')">
                <Input v-model="agentTraceProjectId" type="text" data-testid="settings-observability-agent-trace-project-id" class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
              </Field>
              <Field id="settingsobservabilityview-agent-trace-public-key-ref" :label="$t('views.SettingsObservabilityView.agent_trace_public_key_ref')">
                <Input v-model="agentTracePublicKeyRef" type="text" autocomplete="off" data-testid="settings-observability-agent-trace-public-key-ref" :placeholder="hasAgentTracePublicKeyRef ? $t('views.SettingsObservabilityView.leave_blank_to_keep_existing_key') : $t('views.SettingsObservabilityView.agent_trace_vault_key_placeholder')" class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
                <span v-if="hasAgentTracePublicKeyRef && !agentTracePublicKeyRef" data-testid="settings-observability-agent-trace-public-key-stored" class="mt-1 block text-xs text-muted-foreground">{{ $t('views.SettingsObservabilityView.agent_trace_key_already_stored') }}</span>
              </Field>
              <Field id="settingsobservabilityview-agent-trace-secret-key-ref" :label="$t('views.SettingsObservabilityView.agent_trace_secret_key_ref')">
                <Input v-model="agentTraceSecretKeyRef" type="text" autocomplete="off" data-testid="settings-observability-agent-trace-secret-key-ref" :placeholder="hasAgentTraceSecretKeyRef ? $t('views.SettingsObservabilityView.leave_blank_to_keep_existing_key') : $t('views.SettingsObservabilityView.agent_trace_vault_key_placeholder')" class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
                <span v-if="hasAgentTraceSecretKeyRef && !agentTraceSecretKeyRef" data-testid="settings-observability-agent-trace-secret-key-stored" class="mt-1 block text-xs text-muted-foreground">{{ $t('views.SettingsObservabilityView.agent_trace_key_already_stored') }}</span>
              </Field>
            </div>
          </div>
        </DataCard>

        <!-- Save action error: no refetch loader; the Save button is the
             retry path. -->
        <ErrorAlert
          v-if="formError"
          data-testid="settings-observability-form-error"
          :message="formError"
          :retryable="false"
        />
        <Notice v-if="formSuccess" variant="success" :icon="false" class="text-sm" data-testid="settings-observability-form-success">
          {{ formSuccess }}
        </Notice>

        <Notice
          v-if="testResult"
          :variant="testResult.success ? 'success' : 'danger'"
          :icon="false"
          class="text-sm"
          data-testid="settings-observability-test-result"
        >
          <p class="font-medium">{{ testResult.success ? $t('views.SettingsObservabilityView.connection_successful') : $t('views.SettingsObservabilityView.connection_failed') }}</p>
          <p class="mt-1">{{ testResult.message }}</p>
        </Notice>

        <div v-if="canManage" class="flex items-center gap-3 pt-2">
          <Button
            variant="secondary"
            :disabled="testing"
            class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent disabled:opacity-50"
            data-testid="settings-observability-test-connection"
            @click="testConnection"
          >
            {{ testing ? $t('views.SettingsObservabilityView.testing') : $t('views.SettingsObservabilityView.test_connection') }}
          </Button>
          <div class="flex-1" />
          <Button
            variant="secondary"
            class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent"
            data-testid="settings-observability-reset"
            @click="resetForm"
          >
            {{ $t('views.SettingsObservabilityView.reset') }}
          </Button>
          <Button type="submit" :disabled="saving" data-testid="settings-observability-save">
            {{ saving ? $t('views.SettingsObservabilityView.saving') : $t('views.SettingsObservabilityView.save') }}
          </Button>
        </div>
        <p v-else data-testid="settings-observability-readonly" class="pt-2 text-sm text-muted-foreground">
          {{ $t('views.SettingsObservabilityView.viewer_readonly_note') }}
        </p>
      </form>
    </FeatureGate>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue'
import { useDataFetch } from '../composables/useDataFetch'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { useCurrentUser } from '../composables/useCurrentUser'
import type { components } from '../lib/api/client'
import PageHeader from '../components/shared/PageHeader.vue'
import { usePlanStore } from '../stores/planStore'
import { formatApiError } from '../lib/api/formatError'
import FeatureGate from '../components/FeatureGate.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import DataCard from '../components/ui/DataCard.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Textarea from '../components/ui/Textarea.vue'
import Button from '../components/ui/Button.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import { X } from '@lucide/vue'
import { normalizeVaultKeyNameReference } from '../composables/useAgentResources'

type OtelSettingsResponse = components['schemas']['OtelSettingsResponse']
type TestSpanResult = components['schemas']['TestSpanResult']

interface HeaderRow {
  key: string
  value: string
}

const planStore = usePlanStore()
const { t } = useI18n()

const { loading, error: loadError, load: loadSettings } = useDataFetch(
  async () => {
    const res = await api.GET('/api/v1/settings/observability')
    if (res.data) {
      applySettingsResponse(res.data as unknown as OtelSettingsResponse)
    }
    return res
  },
  { immediate: false }
)

const otlpEndpoint = ref('')
const otlpHeaders = ref<HeaderRow[]>([])
const exportIntervalSeconds = ref(10)
const langsmithEnabled = ref(false)
const langsmithApiKey = ref('')
const showLangsmithKey = ref(false)
const envOverrideActive = ref(false)
const effectiveOtlpEndpoint = ref('')
const hasLangsmithKey = ref(false)
const agentTraceEnabled = ref(false)
const agentTraceProvider = ref('')
const agentTraceHost = ref('')
const agentTraceProjectId = ref('')
const agentTracePublicKeyRef = ref('')
const agentTraceSecretKeyRef = ref('')
const hasAgentTracePublicKeyRef = ref(false)
const hasAgentTraceSecretKeyRef = ref(false)

const saving = ref(false)
const formError = ref<string | null>(null)
const formSuccess = ref<string | null>(null)

const testing = ref(false)
const testResult = ref<TestSpanResult | null>(null)

const { isOperator } = useCurrentUser()

// observability.manage resolves to operator; only operator+ can update config.
const canManage = isOperator
let observabilityFormTimeout: ReturnType<typeof setTimeout> | null = null
let observabilityTestTimeout: ReturnType<typeof setTimeout> | null = null

const savedOtlpHeaders = ref<Record<string, string>>({})

function headersToRows(headers: Record<string, string> | undefined | null): HeaderRow[] {
  return Object.entries(headers ?? {}).map(([key, value]) => ({ key, value }))
}

function rowsToHeaders(rows: HeaderRow[]): Record<string, string> {
  const result: Record<string, string> = {}
  for (const row of rows) {
    const k = row.key.trim()
    if (!k) continue
    const v = row.value
    if (v === '••••••' && savedOtlpHeaders.value[k] !== undefined) {
      result[k] = savedOtlpHeaders.value[k]
    } else {
      result[k] = v
    }
  }
  return result
}

function applySettingsResponse(s: OtelSettingsResponse) {
  otlpEndpoint.value = s.otlp_endpoint
  savedOtlpHeaders.value = { ...s.otlp_headers }
  otlpHeaders.value = headersToRows(s.otlp_headers)
  exportIntervalSeconds.value = s.export_interval_seconds
  langsmithEnabled.value = s.langsmith_enabled
  hasLangsmithKey.value = s.has_langsmith_api_key
  const trace = s.agent_trace
  agentTraceEnabled.value = trace?.enabled ?? false
  agentTraceProvider.value = trace?.provider ?? ''
  agentTraceHost.value = trace?.host ?? ''
  agentTraceProjectId.value = trace?.project_id ?? ''
  hasAgentTracePublicKeyRef.value = trace?.has_public_key_ref ?? false
  hasAgentTraceSecretKeyRef.value = trace?.has_secret_key_ref ?? false
  agentTracePublicKeyRef.value = ''
  agentTraceSecretKeyRef.value = ''
  envOverrideActive.value = s.env_override_active
  effectiveOtlpEndpoint.value = s.effective_otlp_endpoint
}

function resetForm() {
  formError.value = null
  formSuccess.value = null
  testResult.value = null
  void loadSettings()
}

function addHeader() {
  otlpHeaders.value.push({ key: '', value: '' })
}

function removeHeader(index: number) {
  otlpHeaders.value.splice(index, 1)
}

type AgentTraceRefs = {
  publicKeyRef: string | null
  secretKeyRef: string | null
}

type SettingsValidation = {
  error: string | null
  refs: AgentTraceRefs
}

const EMPTY_AGENT_TRACE_REFS: AgentTraceRefs = { publicKeyRef: null, secretKeyRef: null }

function invalidAgentTraceReference(): string {
  return t('views.SettingsObservabilityView.agent_trace_invalid_reference')
}

function validateEndpoint(): string | null {
  if (!otlpEndpoint.value) return null
  try {
    new URL(otlpEndpoint.value)
    return null
  } catch {
    return t('views.SettingsObservabilityView.invalid_endpoint_url_please_enter_a_valid_url_eg_httpsotlpex')
  }
}

function normalizeAgentTraceRef(raw: string): string | null {
  return raw ? normalizeVaultKeyNameReference(raw) : null
}

function isMissingAgentTraceRef(publicRaw: string, secretRaw: string): boolean {
  const publicMissing = !publicRaw && !hasAgentTracePublicKeyRef.value
  const secretMissing = !secretRaw && !hasAgentTraceSecretKeyRef.value
  return publicMissing || secretMissing
}

function isInvalidAgentTraceRef(raw: string, normalized: string | null): boolean {
  return Boolean(raw) && !normalized
}

function validateAgentTraceRefs(): SettingsValidation {
  if (!agentTraceEnabled.value) return { error: null, refs: EMPTY_AGENT_TRACE_REFS }

  const publicRaw = agentTracePublicKeyRef.value.trim()
  const secretRaw = agentTraceSecretKeyRef.value.trim()
  if (isMissingAgentTraceRef(publicRaw, secretRaw)) {
    return { error: invalidAgentTraceReference(), refs: EMPTY_AGENT_TRACE_REFS }
  }

  const refs: AgentTraceRefs = {
    publicKeyRef: normalizeAgentTraceRef(publicRaw),
    secretKeyRef: normalizeAgentTraceRef(secretRaw),
  }
  if (isInvalidAgentTraceRef(publicRaw, refs.publicKeyRef)) {
    return { error: invalidAgentTraceReference(), refs: EMPTY_AGENT_TRACE_REFS }
  }
  if (isInvalidAgentTraceRef(secretRaw, refs.secretKeyRef)) {
    return { error: invalidAgentTraceReference(), refs: EMPTY_AGENT_TRACE_REFS }
  }
  return { error: null, refs }
}

function validateSettings(): SettingsValidation {
  const endpointError = validateEndpoint()
  if (endpointError) return { error: endpointError, refs: EMPTY_AGENT_TRACE_REFS }
  if (exportIntervalSeconds.value < 1) {
    return { error: t('views.SettingsObservabilityView.export_interval_must_be_at_least_1_second'), refs: EMPTY_AGENT_TRACE_REFS }
  }
  return validateAgentTraceRefs()
}

function buildSettingsBody(refs: AgentTraceRefs): Record<string, unknown> {
  const body: Record<string, unknown> = {
    otlp_headers: rowsToHeaders(otlpHeaders.value),
    export_interval_seconds: exportIntervalSeconds.value,
    langsmith_enabled: langsmithEnabled.value,
    agent_trace: {
      enabled: agentTraceEnabled.value,
      provider: agentTraceEnabled.value ? 'langfuse' : agentTraceProvider.value,
      host: agentTraceHost.value,
      project_id: agentTraceProjectId.value,
    },
  }
  const agentTrace = body.agent_trace as Record<string, unknown>
  if (refs.publicKeyRef) agentTrace.public_key_ref = refs.publicKeyRef
  if (refs.secretKeyRef) agentTrace.secret_key_ref = refs.secretKeyRef
  if (otlpEndpoint.value) body.otlp_endpoint = otlpEndpoint.value
  if (langsmithApiKey.value) body.langsmith_api_key = langsmithApiKey.value
  else if (!hasLangsmithKey.value) body.langsmith_api_key = ''
  return body
}

function showSaveSuccess(data: OtelSettingsResponse) {
  applySettingsResponse(data)
  langsmithApiKey.value = ''
  formSuccess.value = t('views.SettingsObservabilityView.settings_saved_successfully')
  if (observabilityFormTimeout) clearTimeout(observabilityFormTimeout)
  observabilityFormTimeout = setTimeout(() => { formSuccess.value = null }, 3000)
}

async function saveSettings() {
  if (!canManage.value) return
  saving.value = true
  formError.value = null
  formSuccess.value = null

  const validation = validateSettings()
  if (validation.error) {
    formError.value = validation.error
    saving.value = false
    return
  }

  try {
    const body = buildSettingsBody(validation.refs)
    const { data, error: err } = await api.PUT('/api/v1/settings/observability', {
      body: body as components['schemas']['OtelSettingsUpdate'],
    })
    if (err) {
      formError.value = t('views.SettingsObservabilityView.save_failed') + ' ' + formatApiError(err)
    } else if (data) {
      showSaveSuccess(data as unknown as OtelSettingsResponse)
    }
  } catch (e: unknown) {
    formError.value = t('views.SettingsObservabilityView.save_failed') + ' ' + formatApiError(e)
  } finally {
    saving.value = false
  }
}

async function testConnection() {
  testing.value = true
  testResult.value = null
  try {
    const headers = rowsToHeaders(otlpHeaders.value)
    const { data, error: err } = await api.POST('/api/v1/settings/observability/test', {
      body: { otlp_endpoint: otlpEndpoint.value, otlp_headers: headers },
    })
    if (err) {
      testResult.value = { success: false, message: formatApiError(err) }
    } else if (data) {
      testResult.value = data as unknown as TestSpanResult
      if (observabilityTestTimeout) clearTimeout(observabilityTestTimeout)
      observabilityTestTimeout = setTimeout(() => { testResult.value = null }, 10000)
    }
  } catch (e: unknown) {
    testResult.value = { success: false, message: formatApiError(e) }
  } finally {
    testing.value = false
  }
}

onBeforeUnmount(() => {
  if (observabilityFormTimeout) clearTimeout(observabilityFormTimeout)
  if (observabilityTestTimeout) clearTimeout(observabilityTestTimeout)
})

onMounted(async () => {
  planStore.fetchPlan()
  await loadSettings()
})
</script>
