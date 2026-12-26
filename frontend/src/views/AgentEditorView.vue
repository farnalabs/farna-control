<template>
  <div class="page-wide py-8">
    <PageHeader
      :title="isEdit ? $t('views.AgentEditorView.edit_title') : $t('views.AgentEditorView.create_title')"
      :subtitle="isEdit ? $t('views.AgentEditorView.edit_subtitle') : $t('views.AgentEditorView.create_subtitle')"
    />

    <div class="mx-auto mt-6 max-w-3xl space-y-4">
      <Notice
        v-if="justCreated && !publishedNotice"
        variant="success"
        live="polite"
        data-testid="agent-editor-created"
      >
        {{ $t('views.AgentEditorView.created_notice') }}
      </Notice>

      <Notice
        v-if="publishedNotice"
        variant="success"
        live="polite"
        data-testid="agent-editor-published"
      >
        {{ publishedNotice }}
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

        <fieldset class="space-y-4">
          <legend class="text-base font-semibold">{{ $t('views.AgentEditorView.basics') }}</legend>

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

          <div class="grid gap-4 sm:grid-cols-2">
            <Field
              id="agent-editor-slug"
              :label="$t('views.AgentEditorView.slug')"
              :help="$t('views.AgentEditorView.slug_help')"
              :error="fieldErrors.slug"
            >
              <Input
                v-model="form.slug"
                :aria-label="$t('views.AgentEditorView.slug')"
                type="text"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
                :placeholder="$t('views.AgentEditorView.slug_placeholder')"
                data-testid="agent-editor-slug"
              />
            </Field>

            <div>
              <label for="agent-editor-kind" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.kind') }}
              </label>
              <AppSelect
                v-model="form.kind"
                input-id="agent-editor-kind"
                :aria-label="$t('views.AgentEditorView.kind')"
                :options="kindOptions"
                option-label="label"
                option-value="value"
                :disabled="isEdit"
                class="w-full"
                data-testid="agent-editor-kind"
              />
              <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.AgentEditorView.kind_help') }}</p>
            </div>
          </div>
        </fieldset>

        <fieldset v-if="!isEdit" class="space-y-3">
          <legend class="text-base font-semibold">{{ $t('views.AgentEditorView.start_from') }}</legend>
          <div>
            <label for="agent-editor-start-mode" class="mb-1 block text-sm font-medium">
              {{ $t('views.AgentEditorView.start_from') }}
            </label>
            <AppSelect
              v-model="startMode"
              input-id="agent-editor-start-mode"
              :aria-label="$t('views.AgentEditorView.start_from')"
              :options="startModeOptions"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="agent-editor-start-mode"
            />
          </div>

          <ErrorAlert
            v-if="sourceError"
            :message="sourceError"
            :retryable="false"
            data-testid="agent-editor-source-error"
          />

          <div v-if="startMode === 'existing'" class="grid gap-3 sm:grid-cols-2">
            <div>
              <label for="agent-editor-start-agent" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.start_agent') }}
              </label>
              <AppSelect
                v-model="selectedAgentId"
                input-id="agent-editor-start-agent"
                :aria-label="$t('views.AgentEditorView.start_agent')"
                :options="sourceAgentOptions"
                option-label="label"
                option-value="value"
                :disabled="sourceLoading"
                class="w-full"
                data-testid="agent-editor-start-agent"
              />
            </div>
            <div>
              <label for="agent-editor-start-version" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.start_version') }}
              </label>
              <AppSelect
                v-model="selectedAgentVersionId"
                input-id="agent-editor-start-version"
                :aria-label="$t('views.AgentEditorView.start_version')"
                :options="sourceVersionOptions"
                option-label="label"
                option-value="value"
                :disabled="!selectedAgentId || sourceLoading"
                class="w-full"
                data-testid="agent-editor-start-version"
              />
            </div>
          </div>

          <div v-if="startMode === 'seeded'">
            <label for="agent-editor-start-example" class="mb-1 block text-sm font-medium">
              {{ $t('views.AgentEditorView.start_example') }}
            </label>
            <AppSelect
              v-model="selectedExampleId"
              input-id="agent-editor-start-example"
              :aria-label="$t('views.AgentEditorView.start_example')"
              :options="sourceExampleOptions"
              option-label="label"
              option-value="value"
              :disabled="sourceLoading"
              class="w-full"
              data-testid="agent-editor-start-example"
            />
          </div>

          <p v-if="basedOnText" class="text-sm text-muted-foreground" data-testid="agent-editor-based-on">
            {{ basedOnText }}
          </p>
        </fieldset>

        <fieldset class="space-y-4">
          <legend class="text-base font-semibold">{{ $t('views.AgentEditorView.how_it_runs') }}</legend>

          <p v-if="isEdit && basedOnText" class="text-sm text-muted-foreground" data-testid="agent-editor-based-on">
            {{ basedOnText }}
          </p>

          <div v-if="form.kind === 'harness'" class="grid gap-4 sm:grid-cols-2">
            <div>
              <label for="agent-editor-harness" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.harness') }}<span class="text-destructive" aria-hidden="true"> *</span>
              </label>
              <AppSelect
                v-model="form.harness"
                input-id="agent-editor-harness"
                :aria-label="$t('views.AgentEditorView.harness')"
                :options="harnessOptions"
                option-label="label"
                option-value="value"
                class="w-full"
                data-testid="agent-editor-harness"
              />
              <p v-if="fieldErrors.harness" id="agent-editor-harness-error" role="alert" aria-live="assertive" class="mt-1 text-xs text-destructive">
                {{ fieldErrors.harness }}
              </p>
            </div>
            <div>
              <label for="agent-editor-model-class" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.model_class') }}<span class="text-destructive" aria-hidden="true"> *</span>
              </label>
              <Input
                v-model="form.model_class"
                :aria-label="$t('views.AgentEditorView.model_class')"
                type="text"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                :placeholder="$t('views.AgentEditorView.model_class_placeholder')"
                data-testid="agent-editor-model-class"
              />
              <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.AgentEditorView.model_class_help') }}</p>
              <p v-if="fieldErrors.model_class" id="agent-editor-model-class-error" role="alert" aria-live="assertive" class="mt-1 text-xs text-destructive">
                {{ fieldErrors.model_class }}
              </p>
            </div>
          </div>

          <div v-if="isEdit && form.kind === 'harness'" class="grid gap-3 sm:grid-cols-2">
            <div>
              <label for="agent-editor-parent-version" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.parent_version') }}
              </label>
              <AppSelect
                v-model="parentVersionId"
                input-id="agent-editor-parent-version"
                :aria-label="$t('views.AgentEditorView.parent_version')"
                :options="parentVersionOptions"
                option-label="label"
                option-value="value"
                class="w-full"
                data-testid="agent-editor-parent-version"
              />
              <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.AgentEditorView.parent_version_help') }}</p>
            </div>
          </div>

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
              {{ $t('views.AgentEditorView.model_backend') }}<span class="text-destructive" aria-hidden="true"> *</span>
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
        </fieldset>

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
          <Button
            v-if="form.kind === 'harness' && canPublish"
            type="button"
            :loading="publishing"
            data-testid="agent-editor-publish"
            @click="publishCurrent"
          >
            {{ $t('views.AgentEditorView.publish') }}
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
import {
  MAX_SLUG_LENGTH,
  SLUG_RE,
  initialAgentForm,
  isValidTemplateId,
  normalizeTemplateId,
  normalizedSlug,
  slugify,
  splitCapabilities,
  splitCommands,
  type SelectOption,
} from '../lib/agentEditorForm'
import { useDataFetch } from '../composables/useDataFetch'
import { usePlanStore } from '../stores/planStore'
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
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type AgentVersionCreate = components['schemas']['AgentVersionCreate']
type AgentVersionUpdate = components['schemas']['AgentVersionUpdate']
type LibraryPrimitive = components['schemas']['LibraryPrimitiveResponse']
type ModelBackendResponse = components['schemas']['ModelBackendResponse']
type SchemaResponse = components['schemas']['farna__api__routes__schemas__SchemaResponse']

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const planStore = usePlanStore()
void planStore.fetchPermissions()

const isEdit = computed(() => route.name === 'agent-edit')
const isCreate = computed(() => !isEdit.value)
const agentId = computed(() => (typeof route.params.id === 'string' ? route.params.id : ''))
const justCreated = computed(() => route.query.created === '1')
const canPublish = computed(() => planStore.userPermissions.includes('agent.publish'))

const form = reactive(initialAgentForm())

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

type PreservableSettings = {
  token_budget?: number | null
  parameter_schema_id?: string | null
  schema_profile?: string | null
}

const preservedSettings = reactive<{
  token_budget: number | null
  parameter_schema_id: string | null
  schema_profile: string | null
}>({ token_budget: null, parameter_schema_id: null, schema_profile: null })

function setPreservedSettings(source: PreservableSettings): void {
  preservedSettings.token_budget = source.token_budget ?? null
  preservedSettings.parameter_schema_id = source.parameter_schema_id ?? null
  preservedSettings.schema_profile = source.schema_profile ?? null
}

function preservedSettingsFields(): Pick<AgentVersionCreate, 'token_budget' | 'parameter_schema_id' | 'schema_profile'> {
  const fields: Pick<AgentVersionCreate, 'token_budget' | 'parameter_schema_id' | 'schema_profile'> = {}
  if (preservedSettings.token_budget !== null) fields.token_budget = preservedSettings.token_budget
  if (preservedSettings.parameter_schema_id !== null) fields.parameter_schema_id = preservedSettings.parameter_schema_id
  if (preservedSettings.schema_profile !== null) {
    fields.schema_profile = preservedSettings.schema_profile as AgentVersionCreate['schema_profile']
  }
  return fields
}

const modelBackends = ref<ModelBackendResponse[]>([])
const schemas = ref<SchemaResponse[]>([])
const submitted = ref(false)
const publishAttempted = ref(false)
const saving = ref(false)
const publishing = ref(false)
const submitError = ref<string | null>(null)
const publishedNotice = ref<string | null>(null)
const catalogueSource = ref<AgentResponse['catalogue_source']>(null)
const divergedFromSource = ref(false)

function provenanceText(source: NonNullable<AgentResponse['catalogue_source']>): string {
  return t('views.AgentEditorView.catalogue_provenance', {
    identifier: source.identifier,
    version: source.version,
    digest: source.digest,
  })
}

const createdId = ref<string | null>(null)
const draftVersionId = ref<string | null>(null)
const parentVersionId = ref('')
const basedOnParentNo = ref<number | null>(null)
const agentVersions = ref<AgentVersionResponse[]>([])

const startMode = ref<'blank' | 'existing' | 'seeded'>(
  route.query.start_from === 'existing' || route.query.start_from === 'seeded' ? route.query.start_from : 'blank',
)
const sourceAgents = ref<AgentResponse[]>([])
const sourceVersions = ref<AgentVersionResponse[]>([])
const sourceExamples = ref<LibraryPrimitive[]>([])
const selectedAgentId = ref('')
const selectedAgentVersionId = ref('')
const selectedExampleId = ref('')
const sourceLoading = ref(false)
const sourceError = ref<string | null>(null)
const startFromLibraryId = ref<string | null>(null)
const sourceAgentsLoaded = ref(false)
const sourceExamplesLoaded = ref(false)

const modelBackendOptions = computed<SelectOption[]>(() =>
  modelBackends.value.map((backend) => ({ value: backend.id, label: backend.display_name || backend.name })),
)
const schemaOptions = computed<SelectOption[]>(() =>
  schemas.value.map((schema) => ({ value: schema.id, label: schema.name })),
)
const harnessOptions = computed<SelectOption[]>(() => [
  { value: 'opencodev1', label: t('views.AgentEditorView.harness_opencodev1') },
  { value: 'opencode', label: t('views.AgentEditorView.harness_opencode') },
  { value: 'claudecode', label: t('views.AgentEditorView.harness_claudecode') },
])
const kindOptions = computed<SelectOption[]>(() => [
  { value: 'harness', label: t('views.AgentEditorView.kind_harness') },
  { value: 'inline_llm', label: t('views.AgentEditorView.kind_inline_llm') },
])
const startModeOptions = computed<SelectOption[]>(() => [
  { value: 'blank', label: t('views.AgentEditorView.start_mode_blank') },
  { value: 'existing', label: t('views.AgentEditorView.start_mode_existing') },
  { value: 'seeded', label: t('views.AgentEditorView.start_mode_seeded') },
])
const selectedAgent = computed(() => sourceAgents.value.find((agent) => agent.id === selectedAgentId.value) ?? null)
const publishedSourceVersions = computed(() => sourceVersions.value.filter((version) => version.status === 'published'))
const publishedAgentVersions = computed(() => agentVersions.value.filter((version) => version.status === 'published'))
const sourceAgentOptions = computed<SelectOption[]>(() => [
  { value: '', label: t('views.AgentEditorView.start_agent_placeholder') },
  ...sourceAgents.value.map((agent) => ({ value: agent.id, label: agent.name })),
])
const sourceVersionOptions = computed<SelectOption[]>(() => [
  { value: '', label: t('views.AgentEditorView.start_version_placeholder') },
  ...publishedSourceVersions.value.map((version) => ({
    value: version.id,
    label: t('views.AgentEditorView.version_option', { version: version.version_no }),
  })),
])
const sourceExampleOptions = computed<SelectOption[]>(() => [
  { value: '', label: t('views.AgentEditorView.start_example_placeholder') },
  ...sourceExamples.value.map((example) => ({ value: example.id, label: example.name })),
])
const parentVersionOptions = computed<SelectOption[]>(() => [
  { value: '', label: t('views.AgentEditorView.parent_version_none') },
  ...publishedAgentVersions.value.map((version) => ({
    value: version.id,
    label: t('views.AgentEditorView.version_option', { version: version.version_no }),
  })),
])
const basedOnText = computed(() => {
  if (!isEdit.value) {
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (startMode.value !== 'existing' || !selectedAgent.value || !version || version.kind !== 'harness') return ''
    return t('views.AgentEditorView.based_on', { agent: selectedAgent.value.name, version: version.version_no })
  }
  if (basedOnParentNo.value == null) return ''
  const parentBelongsToAgent = agentVersions.value.some((version) => version.id === parentVersionId.value)
  if (!parentBelongsToAgent) {
    return t('views.AgentEditorView.based_on_version', { version: basedOnParentNo.value })
  }
  return t('views.AgentEditorView.based_on', { agent: form.name, version: basedOnParentNo.value })
})

function resetForm(): void {
  Object.assign(form, initialAgentForm())
  originalSchemas.input_schema_id = null
  originalSchemas.output_schema_id = null
  setPreservedSettings({})
  createdId.value = null
  draftVersionId.value = null
}

function clearSourceSelection(): void {
  resetForm()
  parentVersionId.value = ''
  basedOnParentNo.value = null
  startFromLibraryId.value = null
}

function applyAgent(agent: AgentResponse): void {
  form.name = agent.name
  form.description = agent.description ?? ''
  form.slug = agent.slug ?? ''
  form.kind = agent.kind ?? 'inline_llm'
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
  setPreservedSettings({
    token_budget: agent.token_budget ?? null,
    parameter_schema_id: agent.parameter_schema_id ?? null,
    schema_profile: agent.schema_profile ?? null,
  })
}

function applyVersionConfig(version: AgentVersionResponse): void {
  form.kind = version.kind
  form.harness = version.harness ?? ''
  form.model_class = version.model_class ?? ''
  form.prompt_template = version.prompt_template ?? ''
  form.model_backend_id = version.model_backend_id ?? undefined
  form.input_schema_id = version.input_schema_id ?? undefined
  form.output_schema_id = version.output_schema_id ?? undefined
  form.required_environment_capabilities = (version.required_environment_capabilities ?? []).join(', ')
  form.agent_commands = (version.agent_commands ?? []).join('\n')
  originalSchemas.input_schema_id = form.input_schema_id ?? null
  originalSchemas.output_schema_id = form.output_schema_id ?? null
  if (version.token_budget != null) preservedSettings.token_budget = version.token_budget
  if (version.parameter_schema_id != null) preservedSettings.parameter_schema_id = version.parameter_schema_id
  if (version.schema_profile != null) preservedSettings.schema_profile = version.schema_profile
}

function applySourceVersion(): void {
  const agent = selectedAgent.value
  const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
  if (!agent || !version) {
    clearSourceSelection()
    return
  }
  setPreservedSettings({
    token_budget: agent.token_budget ?? null,
    parameter_schema_id: agent.parameter_schema_id ?? null,
    schema_profile: agent.schema_profile ?? null,
  })
  form.name = t('views.AgentEditorView.copy_name', { name: agent.name })
  form.description = agent.description ?? ''
  form.slug = ''
  form.kind = version.kind
  applyVersionConfig(version)
  if (version.prompt_template == null) form.prompt_template = agent.prompt_template
  if (!version.model_backend_id && agent.model_backend_id) form.model_backend_id = agent.model_backend_id
  if (!version.input_schema_id && agent.input_schema_id) form.input_schema_id = agent.input_schema_id
  if (!version.output_schema_id && agent.output_schema_id) form.output_schema_id = agent.output_schema_id
  const pinsParent = version.kind === 'harness'
  parentVersionId.value = pinsParent ? version.id : ''
  basedOnParentNo.value = pinsParent ? version.version_no : null
  startFromLibraryId.value = null
}

function applySourceExample(): void {
  const example = sourceExamples.value.find((item) => item.id === selectedExampleId.value)
  if (!example) {
    clearSourceSelection()
    return
  }
  setPreservedSettings({})
  const content = (example.content_json ?? {}) as Record<string, unknown>
  form.name = example.name
  form.description = example.description ?? ''
  form.slug = slugify(example.slug || example.name)
  form.kind = 'inline_llm'
  form.harness = 'opencodev1'
  form.model_class = ''
  form.prompt_template = ''
  form.model_backend_id = undefined
  form.input_schema_id = undefined
  form.output_schema_id = undefined
  form.template_id = ''
  form.required_environment_capabilities = ''
  form.agent_commands = ''
  form.is_executable = true
  if (content.kind === 'harness') form.kind = 'harness'
  if (typeof content.prompt_template === 'string') form.prompt_template = content.prompt_template
  if (typeof content.harness === 'string') form.harness = content.harness
  if (typeof content.model_class === 'string') form.model_class = content.model_class
  if (Array.isArray(content.required_environment_capabilities)) {
    form.required_environment_capabilities = content.required_environment_capabilities
      .filter((item): item is string => typeof item === 'string')
      .join(', ')
  }
  originalSchemas.input_schema_id = null
  originalSchemas.output_schema_id = null
  parentVersionId.value = ''
  basedOnParentNo.value = null
  startFromLibraryId.value = example.id
}

async function loadSourceAgents(): Promise<void> {
  if (sourceAgentsLoaded.value) return
  sourceLoading.value = true
  sourceError.value = null
  try {
    const response = await api.GET('/api/v1/agents', { params: { query: { page: 1, page_size: 100 } } })
    if (response.error) throw new Error(formatApiError(response.error))
    sourceAgents.value = response.data?.items ?? []
    sourceAgentsLoaded.value = true
  } catch (err) {
    sourceError.value = formatApiError(err)
  } finally {
    sourceLoading.value = false
  }
}

async function loadSourceVersions(id: string): Promise<void> {
  sourceLoading.value = true
  sourceError.value = null
  sourceVersions.value = []
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: id }, query: { limit: 100 } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    sourceVersions.value = response.data?.items ?? []
  } catch (err) {
    sourceError.value = formatApiError(err)
  } finally {
    sourceLoading.value = false
  }
}

async function loadSourceExamples(): Promise<void> {
  if (sourceExamplesLoaded.value) return
  sourceLoading.value = true
  sourceError.value = null
  try {
    const response = await api.GET('/api/v1/libraries', {
      params: { query: { primitive_type: 'agent', page: 1, page_size: 100 } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    sourceExamples.value = response.data?.items ?? []
    sourceExamplesLoaded.value = true
  } catch (err) {
    sourceError.value = formatApiError(err)
  } finally {
    sourceLoading.value = false
  }
}

watch(startMode, (mode) => {
  selectedAgentId.value = ''
  selectedAgentVersionId.value = ''
  selectedExampleId.value = ''
  sourceVersions.value = []
  sourceError.value = null
  startFromLibraryId.value = null
  parentVersionId.value = ''
  basedOnParentNo.value = null
  resetForm()
  if (mode === 'existing') void loadSourceAgents()
  if (mode === 'seeded') void loadSourceExamples()
})
watch(selectedAgentId, (id) => {
  selectedAgentVersionId.value = ''
  parentVersionId.value = ''
  basedOnParentNo.value = null
  if (id) void loadSourceVersions(id)
})
watch(selectedAgentVersionId, () => applySourceVersion())
watch(selectedExampleId, () => applySourceExample())
watch(parentVersionId, (id) => {
  if (!isEdit.value) return
  if (!id) {
    basedOnParentNo.value = null
    return
  }
  const version = agentVersions.value.find((item) => item.id === id)
  if (version) basedOnParentNo.value = version.version_no
})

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
      if (form.kind === 'harness') {
        const versionsResp = await api.GET('/api/v1/agents/{agent_id}/versions', {
          params: { path: { agent_id: agentId.value }, query: { limit: 100 } },
        })
        if (versionsResp.error) throw new Error(formatApiError(versionsResp.error))
        agentVersions.value = versionsResp.data?.items ?? []
        const draft = agentVersions.value.find((version) => version.status === 'draft')
        if (draft) {
          draftVersionId.value = draft.id
          applyVersionConfig(draft)
          parentVersionId.value = draft.parent_version_id ?? ''
          basedOnParentNo.value = draft.parent_version_no ?? null
        } else {
          const current = agentVersions.value.find((version) => version.id === agentResp.data.current_version_id)
          if (current) {
            applyVersionConfig(current)
            parentVersionId.value = current.id
            basedOnParentNo.value = current.version_no
          } else {
            parentVersionId.value = agentResp.data.current_version_id ?? ''
            basedOnParentNo.value = null
          }
        }
      }
    } else if (startMode.value === 'existing') {
      await loadSourceAgents()
    } else if (startMode.value === 'seeded') {
      await loadSourceExamples()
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
    publishAttempted.value = false
    submitError.value = null
    publishedNotice.value = null
    parentVersionId.value = ''
    basedOnParentNo.value = null
    agentVersions.value = []
    resetForm()
    startMode.value = route.query.start_from === 'existing' || route.query.start_from === 'seeded' ? route.query.start_from : 'blank'
    selectedAgentId.value = ''
    selectedAgentVersionId.value = ''
    selectedExampleId.value = ''
    sourceAgents.value = []
    sourceVersions.value = []
    sourceExamples.value = []
    sourceAgentsLoaded.value = false
    sourceExamplesLoaded.value = false
    sourceError.value = null
    startFromLibraryId.value = null
    if (fetched.value) void reload()
  },
)

const fieldErrors = computed(() => {
  if (!submitted.value) {
    return {
      name: '',
      description: '',
      slug: '',
      prompt_template: '',
      model_backend_id: '',
      input_schema_id: '',
      output_schema_id: '',
      template_id: '',
      harness: '',
      model_class: '',
    }
  }
  const derivedSlug = normalizedSlug(form.name, form.slug)
  const slugError =
    derivedSlug === null || (derivedSlug.length <= MAX_SLUG_LENGTH && SLUG_RE.test(derivedSlug))
      ? ''
      : t('views.AgentEditorView.slug_invalid')
  const publishOnly = publishAttempted.value && form.kind === 'harness'
  return {
    name: form.name.trim() ? '' : t('views.AgentEditorView.name_required'),
    description: form.description.trim() ? '' : t('views.AgentEditorView.description_required'),
    slug: slugError,
    prompt_template: form.prompt_template.trim() ? '' : t('views.AgentEditorView.prompt_template_required'),
    model_backend_id: isCreate.value && !form.model_backend_id ? t('views.AgentEditorView.model_backend_required') : '',
    input_schema_id:
      isCreate.value && !form.input_schema_id ? t('views.AgentEditorView.input_schema_required') : '',
    output_schema_id:
      isCreate.value && !form.output_schema_id ? t('views.AgentEditorView.output_schema_required') : '',
    template_id: templateIdError(form.template_id),
    harness: publishOnly && !form.harness ? t('views.AgentEditorView.harness_required') : '',
    model_class: publishOnly && !form.model_class.trim() ? t('views.AgentEditorView.model_class_required') : '',
  }
})

const hasFieldErrors = computed(() => Object.values(fieldErrors.value).some((message) => message.length > 0))

function templateIdError(raw: string): string {
  const value = raw.trim()
  if (value.length === 0) return ''
  return isValidTemplateId(value) ? '' : t('views.AgentEditorView.template_id_invalid')
}

function backToPipelines(): void {
  void router.push({ name: 'pipeline-list' })
}

function agentCreateBody(): AgentCreate {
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
    kind: form.kind,
    slug: normalizedSlug(form.name, form.slug),
  }
  if (startFromLibraryId.value) body.library_id = startFromLibraryId.value
  return Object.assign(body, preservedSettingsFields())
}

function agentUpdateBody(): AgentUpdate {
  const body: AgentUpdate = {
    name: form.name.trim(),
    description: form.description.trim(),
    is_executable: form.is_executable,
    prompt_template: form.prompt_template,
    model_backend_id: form.model_backend_id ?? null,
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    template_id: normalizeTemplateId(form.template_id),
    agent_commands: splitCommands(form.agent_commands),
    slug: normalizedSlug(form.name, form.slug),
  }
  // Only send a schema id that actually changed (see originalSchemas).
  if ((form.input_schema_id ?? null) !== originalSchemas.input_schema_id) {
    body.input_schema_id = form.input_schema_id ?? null
  }
  if ((form.output_schema_id ?? null) !== originalSchemas.output_schema_id) {
    body.output_schema_id = form.output_schema_id ?? null
  }
  return Object.assign(body, preservedSettingsFields())
}

function versionCreateBody(): AgentVersionCreate {
  const body: AgentVersionCreate = {
    kind: form.kind,
    harness: form.harness || null,
    model_class: form.model_class.trim() || null,
    model_backend_id: form.model_backend_id,
    prompt_template: form.prompt_template,
    agent_commands: splitCommands(form.agent_commands),
    required_environment_capabilities: splitCapabilities(form.required_environment_capabilities),
    input_schema_id: form.input_schema_id,
    output_schema_id: form.output_schema_id,
  }
  if (parentVersionId.value) body.parent_version_id = parentVersionId.value
  return Object.assign(body, preservedSettingsFields())
}

function versionUpdateBody(): AgentVersionUpdate {
  const created = versionCreateBody()
  return Object.assign(
    {
      parent_version_id: parentVersionId.value || null,
      harness: created.harness,
      model_class: created.model_class,
      model_backend_id: created.model_backend_id,
      prompt_template: created.prompt_template,
      agent_commands: created.agent_commands,
      required_environment_capabilities: created.required_environment_capabilities,
      input_schema_id: created.input_schema_id,
      output_schema_id: created.output_schema_id,
    },
    preservedSettingsFields(),
  )
}

async function saveAgentBasics(): Promise<string | null> {
  if (!isCreate.value || createdId.value) {
    const id = createdId.value ?? agentId.value
    const { error: err } = await api.PATCH('/api/v1/agents/{agent_id}', {
      params: { path: { agent_id: id } },
      body: agentUpdateBody(),
    })
    if (err) {
      submitError.value = formatApiError(err)
      return null
    }
    return id
  }
  const { data, error: err } = await api.POST('/api/v1/agents', { body: agentCreateBody() })
  if (err) {
    submitError.value = formatApiError(err)
    return null
  }
  if (!data?.id) {
    submitError.value = t('views.AgentEditorView.create_failed')
    return null
  }
  createdId.value = data.id
  return data.id
}

async function saveHarnessDraft(id: string): Promise<string | null> {
  if (form.kind !== 'harness') return null
  if (draftVersionId.value) {
    const { data, error: err } = await api.PATCH('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: id, version_id: draftVersionId.value } },
      body: versionUpdateBody(),
    })
    if (err) {
      submitError.value = formatApiError(err)
      return null
    }
    return data?.id ?? draftVersionId.value
  }
  const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions', {
    params: { path: { agent_id: id } },
    body: versionCreateBody(),
  })
  if (err) {
    submitError.value = formatApiError(err)
    return null
  }
  if (!data?.id) {
    submitError.value = t('views.AgentEditorView.create_failed')
    return null
  }
  draftVersionId.value = data.id
  return data.id
}

async function submit(): Promise<void> {
  submitted.value = true
  publishAttempted.value = false
  submitError.value = null
  publishedNotice.value = null
  if (hasFieldErrors.value) {
    submitError.value = t('views.AgentEditorView.validation_failed')
    return
  }
  saving.value = true
  try {
    const id = await saveAgentBasics()
    if (!id) return
    if (form.kind === 'harness') {
      const versionId = await saveHarnessDraft(id)
      if (!versionId) return
    }
    if (isCreate.value) {
      await router.replace({ name: 'agent-edit', params: { id }, query: { created: '1' } })
      return
    }
    const agentResp = await api.GET('/api/v1/agents/{agent_id}', {
      params: { path: { agent_id: id } },
    })
    if (!agentResp.error) applyAgent(agentResp.data)
    if (route.query.created) {
      await router.replace({ name: 'agent-edit', params: { id }, query: {} })
    }
  } catch (err) {
    submitError.value = formatApiError(err)
  } finally {
    saving.value = false
  }
}

async function publishCurrent(): Promise<void> {
  submitted.value = true
  publishAttempted.value = true
  submitError.value = null
  publishedNotice.value = null
  if (hasFieldErrors.value) {
    submitError.value = t('views.AgentEditorView.validation_failed')
    return
  }
  saving.value = true
  publishing.value = true
  try {
    const id = await saveAgentBasics()
    if (!id) return
    const versionId = await saveHarnessDraft(id)
    if (!versionId) return
    const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions/{version_id}/publish', {
      params: { path: { agent_id: id, version_id: versionId } },
    })
    if (err) {
      submitError.value = formatApiError(err)
      return
    }
    if (!data) {
      submitError.value = t('views.AgentEditorView.create_failed')
      return
    }
    draftVersionId.value = null
    parentVersionId.value = data.id
    basedOnParentNo.value = data.version_no
    agentVersions.value = [data, ...agentVersions.value.filter((version) => version.id !== data.id)]
    const notice = t('views.AgentEditorView.publish_success', {
      version: data.version_no,
      digest: data.bundle_digest || data.resolved_digest || t('common.not_available'),
    })
    publishedNotice.value = notice
  } catch (err) {
    submitError.value = formatApiError(err)
  } finally {
    saving.value = false
    publishing.value = false
  }
}
</script>
