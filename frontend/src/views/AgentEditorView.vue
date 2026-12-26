<template>
  <div class="page-wide py-8">
    <PageHeader
      :title="isEdit ? $t('views.AgentEditorView.edit_title') : $t('views.AgentEditorView.create_title')"
      :subtitle="isEdit ? $t('views.AgentEditorView.edit_subtitle') : $t('views.AgentEditorView.create_subtitle')"
    />

    <div class="mx-auto mt-6 max-w-3xl space-y-4">
      <Notice
        v-if="justCreated"
        variant="success"
        live="polite"
        data-testid="agent-editor-created"
      >
        {{ $t('views.AgentEditorView.created_notice') }}
      </Notice>

      <ErrorAlert
        v-if="error"
        :message="error"
        :on-retry="reload"
        data-testid="agent-editor-load-error"
      />

      <div v-else-if="!ready" data-testid="agent-editor-loading">
        <LoadingSpinner />
        <output class="sr-only">{{ $t('common.loading') }}</output>
      </div>

      <form v-else class="space-y-5" novalidate @submit.prevent="submit">
        <div
          v-if="catalogueSource"
          class="rounded-lg border border-border bg-muted/30 px-4 py-3"
          data-testid="agent-editor-catalogue-source"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h2 class="text-sm font-semibold">
              {{ $t('views.AgentEditorView.catalogue_provenance_label') }}
            </h2>
            <Badge
              :variant="divergedFromSource ? 'warning' : 'success'"
              data-testid="agent-editor-catalogue-source-status"
            >
              {{ divergedFromSource ? $t('views.AgentEditorView.catalogue_source_diverged') : $t('views.AgentEditorView.catalogue_source_matches') }}
            </Badge>
          </div>
          <p
            class="mt-1 break-all text-xs text-muted-foreground"
            data-testid="agent-editor-catalogue-source-provenance"
          >
            {{ provenanceText(catalogueSource) }}
          </p>
          <p class="mt-1 text-xs text-muted-foreground">
            {{ $t('views.AgentEditorView.catalogue_provenance_note') }}
          </p>
        </div>

        <Field
          id="agent-editor-name"
          :label="$t('views.AgentEditorView.name')"
          :error="fieldErrors.name"
          required
        >
          <Input
            v-model="form.name"
            :aria-label="$t('views.AgentEditorView.name')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('views.AgentEditorView.name_placeholder')"
            data-testid="agent-editor-name"
          />
        </Field>

        <Field
          id="agent-editor-description"
          :label="$t('views.AgentEditorView.description')"
          :help="$t('views.AgentEditorView.description_help')"
          :error="fieldErrors.description"
          required
        >
          <Textarea
            v-model="form.description"
            :aria-label="$t('views.AgentEditorView.description')"
            rows="3"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('views.AgentEditorView.description_placeholder')"
            data-testid="agent-editor-description"
          />
        </Field>

        <Field
          id="agent-editor-prompt"
          :label="$t('views.AgentEditorView.prompt_template')"
          :help="$t('views.AgentEditorView.prompt_template_help')"
          :error="fieldErrors.prompt_template"
          required
        >
          <Textarea
            v-model="form.prompt_template"
            :aria-label="$t('views.AgentEditorView.prompt_template')"
            rows="8"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs"
            :placeholder="$t('views.AgentEditorView.prompt_template_placeholder')"
            data-testid="agent-editor-prompt"
          />
        </Field>

        <div>
          <label for="agent-editor-model-backend" class="mb-1 block text-sm font-medium">
            {{ $t('views.AgentEditorView.model_backend') }}<span v-if="isCreate" class="text-destructive" aria-hidden="true"> *</span>
          </label>
          <AppSelect
            v-model="form.model_backend_id"
            input-id="agent-editor-model-backend"
            :aria-label="$t('views.AgentEditorView.model_backend')"
            :placeholder="$t('views.AgentEditorView.model_backend_placeholder')"
            :options="modelBackendOptions"
            option-label="label"
            option-value="value"
            filter
            class="w-full"
            data-testid="agent-editor-model-backend"
          >
            <template #option="{ option }">
              <span :data-value="option.value">{{ option.label }}</span>
            </template>
          </AppSelect>
          <p class="mt-1 text-xs text-muted-foreground">
            {{ $t('views.AgentEditorView.model_backend_help') }}
          </p>
          <p
            v-if="fieldErrors.model_backend_id"
            id="agent-editor-model-backend-error"
            role="alert"
            aria-live="assertive"
            class="mt-1 text-xs text-destructive"
          >
            {{ fieldErrors.model_backend_id }}
          </p>
        </div>

        <div>
          <label for="agent-editor-input-schema" class="mb-1 block text-sm font-medium">
            {{ $t('views.AgentEditorView.input_schema') }}<span v-if="isCreate" class="text-destructive" aria-hidden="true"> *</span>
          </label>
          <AppSelect
            v-model="form.input_schema_id"
            input-id="agent-editor-input-schema"
            :aria-label="$t('views.AgentEditorView.input_schema')"
            :placeholder="$t('views.AgentEditorView.schema_placeholder')"
            :options="schemaOptions"
            option-label="label"
            option-value="value"
            filter
            class="w-full"
            data-testid="agent-editor-input-schema"
          >
            <template #option="{ option }">
              <span :data-value="option.value">{{ option.label }}</span>
            </template>
          </AppSelect>
          <p
            v-if="fieldErrors.input_schema_id"
            id="agent-editor-input-schema-error"
            role="alert"
            aria-live="assertive"
            class="mt-1 text-xs text-destructive"
          >
            {{ fieldErrors.input_schema_id }}
          </p>
        </div>

        <div>
          <label for="agent-editor-output-schema" class="mb-1 block text-sm font-medium">
            {{ $t('views.AgentEditorView.output_schema') }}<span v-if="isCreate" class="text-destructive" aria-hidden="true"> *</span>
          </label>
          <AppSelect
            v-model="form.output_schema_id"
            input-id="agent-editor-output-schema"
            :aria-label="$t('views.AgentEditorView.output_schema')"
            :placeholder="$t('views.AgentEditorView.schema_placeholder')"
            :options="schemaOptions"
            option-label="label"
            option-value="value"
            filter
            class="w-full"
            data-testid="agent-editor-output-schema"
          >
            <template #option="{ option }">
              <span :data-value="option.value">{{ option.label }}</span>
            </template>
          </AppSelect>
          <p
            v-if="fieldErrors.output_schema_id"
            id="agent-editor-output-schema-error"
            role="alert"
            aria-live="assertive"
            class="mt-1 text-xs text-destructive"
          >
            {{ fieldErrors.output_schema_id }}
          </p>
        </div>

        <Field
          id="agent-editor-template-id"
          :label="$t('views.AgentEditorView.template_id')"
          :help="$t('views.AgentEditorView.template_id_help')"
          :error="fieldErrors.template_id"
        >
          <Input
            v-model="form.template_id"
            :aria-label="$t('views.AgentEditorView.template_id')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('views.AgentEditorView.template_id_placeholder')"
            data-testid="agent-editor-template-id"
          />
        </Field>

        <Field
          id="agent-editor-capabilities"
          :label="$t('views.AgentEditorView.required_environment_capabilities')"
          :help="$t('views.AgentEditorView.required_environment_capabilities_help')"
        >
          <Input
            v-model="form.required_environment_capabilities"
            :aria-label="$t('views.AgentEditorView.required_environment_capabilities')"
            type="text"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('views.AgentEditorView.required_environment_capabilities_placeholder')"
            data-testid="agent-editor-capabilities"
          />
        </Field>

        <Field
          id="agent-editor-commands"
          :label="$t('views.AgentEditorView.agent_commands')"
          :help="$t('views.AgentEditorView.agent_commands_help')"
        >
          <Textarea
            v-model="form.agent_commands"
            :aria-label="$t('views.AgentEditorView.agent_commands')"
            rows="4"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs"
            :placeholder="$t('views.AgentEditorView.agent_commands_placeholder')"
            data-testid="agent-editor-commands"
          />
        </Field>

        <div>
          <Checkbox
            v-model="form.is_executable"
            data-testid="agent-editor-executable"
            label-class="text-sm font-medium"
          >
            {{ $t('views.AgentEditorView.executable') }}
          </Checkbox>
          <p class="mt-1 text-xs text-muted-foreground">
            {{ $t('views.AgentEditorView.executable_help') }}
          </p>
        </div>

        <ErrorAlert
          v-if="submitError"
          :message="submitError"
          :retryable="false"
          data-testid="agent-editor-submit-error"
        />

        <div class="flex flex-wrap justify-end gap-2">
          <Button
            type="button"
            variant="secondary"
            data-testid="agent-editor-cancel"
            @click="backToPipelines"
          >
            {{ $t('views.AgentEditorView.back_to_pipelines') }}
          </Button>
          <Button
            type="submit"
            :loading="saving"
            data-testid="agent-editor-submit"
          >
            {{ isEdit ? $t('views.AgentEditorView.save_changes') : $t('views.AgentEditorView.create_agent') }}
          </Button>
        </div>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { useDataFetch } from '../composables/useDataFetch'
import AppSelect from '../components/shared/AppSelect.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import Notice from '../components/shared/Notice.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Textarea from '../components/ui/Textarea.vue'

type AgentResponse = components['schemas']['AgentResponse']
type AgentCreate = components['schemas']['AgentCreate']
type AgentUpdate = components['schemas']['AgentUpdate']
type ModelBackendResponse = components['schemas']['ModelBackendResponse']
type SchemaResponse = components['schemas']['farna__api__routes__schemas__SchemaResponse']

interface SelectOption {
  value: string
  label: string
}

const route = useRoute()
const router = useRouter()
const { t } = useI18n()

const isEdit = computed(() => route.name === 'agent-edit')
const isCreate = computed(() => !isEdit.value)
const agentId = computed(() => (typeof route.params.id === 'string' ? route.params.id : ''))
const justCreated = computed(() => route.query.created === '1')

const form = reactive({
  name: '',
  description: '',
  prompt_template: '',
  model_backend_id: undefined as string | undefined,
  input_schema_id: undefined as string | undefined,
  output_schema_id: undefined as string | undefined,
  template_id: '',
  required_environment_capabilities: '',
  agent_commands: '',
  is_executable: true,
})

/**
 * The agent's loaded schema bindings, kept so an edit only sends a schema id
 * when the operator actually changed it. The PATCH resolves an omitted version
 * to the org's "latest" placeholder, so re-sending an unchanged id would
 * silently move a pinned binding to latest.
 */
const originalSchemas = reactive({
  input_schema_id: null as string | null,
  output_schema_id: null as string | null,
})

const modelBackends = ref<ModelBackendResponse[]>([])
const schemas = ref<SchemaResponse[]>([])
const submitted = ref(false)
const saving = ref(false)
const submitError = ref<string | null>(null)
const catalogueSource = ref<AgentResponse['catalogue_source']>(null)
const divergedFromSource = ref(false)

function provenanceText(source: NonNullable<AgentResponse['catalogue_source']>): string {
  return t('views.AgentEditorView.catalogue_provenance', {
    identifier: source.identifier,
    version: source.version,
    digest: source.digest,
  })
}

const modelBackendOptions = computed<SelectOption[]>(() =>
  modelBackends.value.map((backend) => ({ value: backend.id, label: backend.display_name || backend.name })),
)
const schemaOptions = computed<SelectOption[]>(() =>
  schemas.value.map((schema) => ({ value: schema.id, label: schema.name })),
)

/** Split a comma/whitespace separated string into a de-duplicated list. */
function splitCapabilities(raw: string): string[] {
  const seen = new Set<string>()
  for (const part of raw.split(/[\s,]+/)) {
    const value = part.trim()
    if (value) seen.add(value)
  }
  return [...seen]
}

/** Split a newline separated block into the command list (null when empty). */
function splitCommands(raw: string): string[] | null {
  const lines = raw
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  return lines.length > 0 ? lines : null
}

function applyAgent(agent: AgentResponse): void {
  form.name = agent.name
  form.description = agent.description ?? ''
  form.prompt_template = agent.prompt_template
  form.model_backend_id = agent.model_backend_id ?? undefined
  form.input_schema_id = agent.input_schema_id ?? undefined
  form.output_schema_id = agent.output_schema_id ?? undefined
  form.template_id = agent.template_id ?? ''
  form.required_environment_capabilities = (agent.required_environment_capabilities ?? []).join(', ')
  form.agent_commands = (agent.agent_commands ?? []).join('\n')
  form.is_executable = agent.is_executable
  originalSchemas.input_schema_id = agent.input_schema_id
  originalSchemas.output_schema_id = agent.output_schema_id
  catalogueSource.value = agent.catalogue_source ?? null
  divergedFromSource.value = agent.diverged_from_source ?? false
}

const { loading, error, fetched, load: reload } = useDataFetch<null>(
  async () => {
    const [backendsResp, schemasResp] = await Promise.all([
      api.GET('/api/v1/model-backends', { params: { query: { page: 1, page_size: 100 } } }),
      api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
    ])
    if (backendsResp.error) throw new Error(formatApiError(backendsResp.error))
    if (schemasResp.error) throw new Error(formatApiError(schemasResp.error))
    modelBackends.value = backendsResp.data?.items ?? []
    schemas.value = schemasResp.data?.items ?? []

    if (isEdit.value) {
      if (!agentId.value) throw new Error(t('views.AgentEditorView.load_agent_failed'))
      const agentResp = await api.GET('/api/v1/agents/{agent_id}', {
        params: { path: { agent_id: agentId.value } },
      })
      if (agentResp.error) throw new Error(formatApiError(agentResp.error))
      applyAgent(agentResp.data)
    }
    return { data: null }
  },
)

const ready = computed(() => !loading.value && !error.value && fetched.value)

// Vue Router reuses this component instance when both agent routes resolve to
// the same view (create -> edit after a create, or one edit URL -> another), so
// the load is re-run on a route change instead of relying on a remount.
watch(
  () => [route.name, route.params.id],
  () => {
    submitted.value = false
    submitError.value = null
    if (fetched.value) void reload()
  },
)

const fieldErrors = computed(() => {
  if (!submitted.value) {
    return {
      name: '',
      description: '',
      prompt_template: '',
      model_backend_id: '',
      input_schema_id: '',
      output_schema_id: '',
      template_id: '',
    }
  }
  return {
    name: form.name.trim() ? '' : t('views.AgentEditorView.name_required'),
    description: form.description.trim() ? '' : t('views.AgentEditorView.description_required'),
    prompt_template: form.prompt_template.trim() ? '' : t('views.AgentEditorView.prompt_template_required'),
    model_backend_id:
      isCreate.value && !form.model_backend_id ? t('views.AgentEditorView.model_backend_required') : '',
    input_schema_id:
      isCreate.value && !form.input_schema_id ? t('views.AgentEditorView.input_schema_required') : '',
    output_schema_id:
      isCreate.value && !form.output_schema_id ? t('views.AgentEditorView.output_schema_required') : '',
    template_id: templateIdError(form.template_id),
  }
})

const hasFieldErrors = computed(() => Object.values(fieldErrors.value).some((message) => message.length > 0))

/** A canonical hyphenated UUID, the form the API parses as ``uuid.UUID``. */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/**
 * The template id is a UUID foreign key to ``composite_templates.id``. The API
 * types it as ``uuid.UUID``, so a name such as "opencode" is now a hard 422
 * instead of a silently-nulled null (FAR-3056). An empty value stays valid and
 * means "no template" (an inline agent).
 */
function templateIdError(raw: string): string {
  const value = raw.trim()
  if (value.length === 0) return ''
  return UUID_RE.test(value) ? '' : t('views.AgentEditorView.template_id_invalid')
}

/**
 * Trim the template id: empty means "no template" (inline agent) and is sent
 * unchanged as null. UUID validation is the single ``fieldErrors.template_id``
 * check, which blocks submit before either save path runs, so a non-empty value
 * reaching here has already passed; return it trimmed.
 */
function normalizeTemplateId(raw: string): string | null {
  const value = raw.trim()
  return value.length > 0 ? value : null
}

function backToPipelines(): void {
  void router.push({ name: 'pipeline-list' })
}

async function createAgent(): Promise<void> {
  const body: AgentCreate = {
    name: form.name.trim(),
    description: form.description.trim(),
    is_executable: form.is_executable,
    input_schema_id: form.input_schema_id ?? '',
    output_schema_id: form.output_schema_id ?? '',
    prompt_template: form.prompt_template,
    model_backend_id: form.model_backend_id ?? '',
    prompt_always_visible: false,
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    template_id: normalizeTemplateId(form.template_id),
    agent_commands: splitCommands(form.agent_commands),
  }
  const { data, error: err } = await api.POST('/api/v1/agents', { body })
  if (err) {
    submitError.value = formatApiError(err)
    return
  }
  await router.replace({ name: 'agent-edit', params: { id: data.id }, query: { created: '1' } })
}

async function updateAgent(): Promise<void> {
  const body: AgentUpdate = {
    name: form.name.trim(),
    description: form.description.trim(),
    is_executable: form.is_executable,
    prompt_template: form.prompt_template,
    model_backend_id: form.model_backend_id ?? null,
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    template_id: normalizeTemplateId(form.template_id),
    agent_commands: splitCommands(form.agent_commands),
  }
  // Only send a schema id that actually changed (see originalSchemas).
  if ((form.input_schema_id ?? null) !== originalSchemas.input_schema_id) {
    body.input_schema_id = form.input_schema_id ?? null
  }
  if ((form.output_schema_id ?? null) !== originalSchemas.output_schema_id) {
    body.output_schema_id = form.output_schema_id ?? null
  }
  const { error: err } = await api.PATCH('/api/v1/agents/{agent_id}', {
    params: { path: { agent_id: agentId.value } },
    body,
  })
  if (err) {
    submitError.value = formatApiError(err)
    return
  }
  const agentResp = await api.GET('/api/v1/agents/{agent_id}', {
    params: { path: { agent_id: agentId.value } },
  })
  if (!agentResp.error) applyAgent(agentResp.data)
  if (route.query.created) {
    await router.replace({ name: 'agent-edit', params: { id: agentId.value }, query: {} })
  }
}

async function submit(): Promise<void> {
  submitted.value = true
  submitError.value = null
  if (hasFieldErrors.value) {
    submitError.value = t('views.AgentEditorView.validation_failed')
    return
  }
  saving.value = true
  try {
    if (isEdit.value) await updateAgent()
    else await createAgent()
  } catch (err) {
    submitError.value = formatApiError(err)
  } finally {
    saving.value = false
  }
}
</script>
