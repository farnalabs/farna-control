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
        <BaseCard v-if="catalogueSource" variant="muted" padding="md" data-testid="agent-editor-catalogue-source">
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
        </BaseCard>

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
            :error="fieldErrors.capabilities"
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

        <fieldset v-if="form.kind === 'harness'" class="space-y-5" data-testid="agent-editor-resources">
          <legend class="text-base font-semibold">{{ $t('views.AgentEditorView.resources') }}</legend>

          <AgentInheritanceSummary
            v-if="showInheritanceSection"
            :preview="displayPreview"
            :parent-label="inheritanceParentLabel"
            :parent-newer-version="parentNewerVersion"
            :can-rebase="canEditAgent"
            :rebasing="rebasing"
            :show-parent-check="showParentCheck"
            :checking-parent="checkingParent"
            :check-message="parentCheckMessage"
            :check-error="parentCheckError"
            @rebase="rebaseOntoNewerParent"
            @check-parent="checkParentUpdates"
          />
          <Notice
            v-if="inheritanceNotice"
            variant="success"
            live="polite"
            data-testid="agent-inheritance-notice"
          >
            {{ inheritanceNotice }}
          </Notice>
          <AgentResolvedPreview
            v-if="showInheritanceSection"
            :preview="displayPreview"
            :loading="previewLoading"
            :error="previewError"
            :on-retry="refreshPreview"
          />
          <p v-else class="text-xs text-muted-foreground" data-testid="agent-editor-preview-hint">
            {{ $t('views.AgentEditorView.preview_after_save') }}
          </p>

          <BaseCard padding="sm" class="space-y-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.role_guidance_snippets') }}</h3>
            <p class="text-xs text-muted-foreground">{{ $t('views.AgentEditorView.snippets_help') }}</p>
            <ErrorAlert
              v-if="snippetCatalogError"
              :message="snippetCatalogError"
              :retryable="false"
              data-testid="agent-editor-snippet-catalog-error"
            />
            <AgentSnippetEditor
              v-model="snippetOps"
              :catalog="snippetCatalog"
              :inherited="inheritedSnippets"
            />
          </BaseCard>

          <BaseCard padding="sm" class="space-y-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.skills_files') }}</h3>
            <p class="text-xs text-muted-foreground">{{ $t('views.AgentEditorView.skills_files_help') }}</p>
            <AgentFileEditor v-model="fileOps" :inherited="inheritedFiles" />
          </BaseCard>

          <BaseCard padding="sm" class="space-y-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.mcp_servers') }}</h3>
            <p class="text-xs text-muted-foreground">{{ $t('views.AgentEditorView.mcp_servers_help') }}</p>
            <ErrorAlert
              v-if="mcpCatalogError"
              :message="mcpCatalogError"
              :retryable="false"
              data-testid="agent-editor-mcp-catalog-error"
            />
            <AgentMcpEditor v-model="mcpOps" :servers="mcpServers" :inherited="inheritedMcp" />
          </BaseCard>

          <BaseCard padding="sm" class="space-y-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.secret_references') }}</h3>
            <AgentSecretEditor
              v-model="secretOps"
              :inherited="inheritedSecrets"
              :can-use-secrets="canEditSecrets"
            />
          </BaseCard>

          <BaseCard padding="sm" class="space-y-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.tool_permissions') }}</h3>
            <AgentPermissionsEditor v-model="localPermissions" :preview="displayPreview" />
          </BaseCard>

          <p
            v-if="resourceValidationError"
            class="text-sm text-destructive"
            role="alert"
            data-testid="agent-editor-resource-error"
          >
            {{ resourceValidationError }}
          </p>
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
import {
  buildParentVersionOptions,
  computeFieldErrors,
  initialAgentForm,
  type SelectOption,
} from '../lib/agentEditorForm'
import {
  clearPreservedSettings,
  createPreservedSettings,
  setPreservedSettings,
  versionCreateBody,
  versionUpdateBody,
  type AgentEditorPayloadContext,
} from '../lib/agentEditorPayloads'
import {
  emptyResourceOps,
  resourceOpsFromVersion,
  resourceValidationError as computeResourceValidationError,
} from '../lib/agentEditorResources'
import { createAgentEditorLoader } from '../composables/useAgentEditorLoader'
import { useAgentEditorPreview } from '../composables/useAgentEditorPreview'
import { useAgentEditorSave } from '../composables/useAgentEditorSave'
import { useAgentEditorSources } from '../composables/useAgentEditorSources'
import { inheritedPermissionValues } from '../composables/useAgentInheritance'
import {
  isPermissionValue,
  type AgentFileOperation,
  type AgentMcpOperation,
  type AgentPermissionValue,
  type AgentSecretRefOperation,
  type AgentSnippetOperation,
} from '../composables/useAgentResources'
import { useDataFetch } from '../composables/useDataFetch'
import { usePlanStore } from '../stores/planStore'
import AppSelect from '../components/shared/AppSelect.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import Notice from '../components/shared/Notice.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import AgentFileEditor from '../components/agents/AgentFileEditor.vue'
import AgentInheritanceSummary from '../components/agents/AgentInheritanceSummary.vue'
import AgentMcpEditor from '../components/agents/AgentMcpEditor.vue'
import AgentPermissionsEditor from '../components/agents/AgentPermissionsEditor.vue'
import AgentResolvedPreview from '../components/agents/AgentResolvedPreview.vue'
import AgentSecretEditor from '../components/agents/AgentSecretEditor.vue'
import AgentSnippetEditor from '../components/agents/AgentSnippetEditor.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Textarea from '../components/ui/Textarea.vue'

type AgentResponse = components['schemas']['AgentResponse']
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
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
const originalSchemas = reactive({
  input_schema_id: null as string | null,
  output_schema_id: null as string | null,
})
const preservedSettings = reactive(createPreservedSettings())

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
const parentAgentId = ref<string | null>(null)
const parentAgentName = ref('')
const startFromLibraryId = ref<string | null>(null)
const startMode = ref<'blank' | 'existing' | 'seeded'>(
  route.query.start_from === 'existing' || route.query.start_from === 'seeded' ? route.query.start_from : 'blank',
)

const snippetOps = ref<AgentSnippetOperation[]>([])
const fileOps = ref<AgentFileOperation[]>([])
const mcpOps = ref<AgentMcpOperation[]>([])
const secretOps = ref<AgentSecretRefOperation[]>([])
const localPermissions = ref<Record<string, AgentPermissionValue | null>>({})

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
  setPreservedSettings(agent, preservedSettings)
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

function applyVersionResources(version: AgentVersionResponse): void {
  const ops = resourceOpsFromVersion(version)
  snippetOps.value = ops.snippetOps
  fileOps.value = ops.fileOps
  mcpOps.value = ops.mcpOps
  secretOps.value = ops.secretOps
  localPermissions.value = ops.localPermissions
}

function resetResourceOps(): void {
  const empty = emptyResourceOps()
  snippetOps.value = empty.snippetOps
  fileOps.value = empty.fileOps
  mcpOps.value = empty.mcpOps
  secretOps.value = empty.secretOps
  localPermissions.value = empty.localPermissions
}

let previewApi: ReturnType<typeof useAgentEditorPreview> | null = null

function resetResourceState(): void {
  resetResourceOps()
  previewApi?.resetPreviewState()
}

function resetForm(): void {
  Object.assign(form, initialAgentForm())
  originalSchemas.input_schema_id = null
  originalSchemas.output_schema_id = null
  clearPreservedSettings(preservedSettings)
  createdId.value = null
  draftVersionId.value = null
  resetResourceState()
}

function clearSourceSelection(): void {
  resetForm()
  parentVersionId.value = ''
  basedOnParentNo.value = null
  parentAgentId.value = null
  parentAgentName.value = ''
  startFromLibraryId.value = null
}

const canEditAgent = computed(() => {
  const permission = isEdit.value ? 'agent.update' : 'agent.create'
  return planStore.userPermissions.includes(permission)
})
const canEditSecrets = computed(
  () => planStore.permissionsSource === 'server' && planStore.userPermissions.includes('secret.use'),
)

const sources = useAgentEditorSources({
  isEdit,
  form,
  originalSchemas,
  preservedSettings,
  parentVersionId,
  basedOnParentNo,
  parentAgentId,
  parentAgentName,
  startFromLibraryId,
  startMode,
  applyVersionConfig,
  clearSourceSelection,
  resetForm,
  resetResourceState,
  onHarnessSourceVersion: (sourceAgentId, versionId) => {
    void previewApi?.ensureResourceCatalogs()
    void previewApi?.loadPreview(sourceAgentId, versionId, true)
  },
})
const {
  selectedAgentId,
  selectedAgentVersionId,
  selectedExampleId,
  sourceLoading,
  sourceError,
  selectedAgent,
  publishedSourceVersions,
  sourceAgentOptions,
  sourceVersionOptions,
  sourceExampleOptions,
  loadSourceAgents,
  loadSourceExamples,
  resetSourceState,
} = sources
const sourceVersions = sources.sourceVersions

function payloadContext(): AgentEditorPayloadContext {
  return {
    form,
    originalSchemas,
    preservedSettings,
    parentVersionId: parentVersionId.value,
    startFromLibraryId: startFromLibraryId.value,
    canEditSecrets: canEditSecrets.value,
    localPermissions: localPermissions.value,
    snippetOps: snippetOps.value,
    fileOps: fileOps.value,
    mcpOps: mcpOps.value,
    secretOps: secretOps.value,
  }
}

const previewState = useAgentEditorPreview({
  isEdit,
  agentId,
  form,
  agentVersions,
  draftVersionId,
  parentVersionId,
  basedOnParentNo,
  parentAgentId,
  parentAgentName,
  selectedAgentId,
  selectedAgentVersionId,
  sourceVersions,
  canEditAgent,
  submitError,
  versionCreateBody: () => versionCreateBody(payloadContext()),
  versionUpdateBody: (options) => versionUpdateBody(payloadContext(), options),
})
previewApi = previewState

const {
  snippetCatalog,
  snippetCatalogError,
  mcpServers,
  mcpCatalogError,
  previewLoading,
  previewError,
  parentNewerVersion,
  parentContext,
  parentCheckMessage,
  parentCheckError,
  checkingParent,
  rebasing,
  inheritanceNotice,
  displayPreview,
  inheritedSnippets,
  inheritedFiles,
  inheritedMcp,
  inheritedSecrets,
  showParentCheck,
  refreshPreview,
  recomputeParentNewer,
  loadPreview,
  ensureResourceCatalogs,
  loadParentContext,
  checkParentUpdates,
  rebaseOntoNewerParent,
} = previewState

const inheritanceParentLabel = computed(() => {
  if (!isEdit.value) {
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (!selectedAgent.value || !version) return ''
    return `${selectedAgent.value.name} v${version.version_no}`
  }
  if (basedOnParentNo.value == null) return ''
  const parentIsOwnVersion = agentVersions.value.some((version) => version.id === parentVersionId.value)
  const parentName = parentAgentName.value || parentContext.value?.agentName || (parentIsOwnVersion ? form.name : '')
  if (!parentName) return t('views.AgentEditorView.parent_version_label', { version: basedOnParentNo.value })
  return `${parentName} v${basedOnParentNo.value}`
})

const showInheritanceSection = computed(() => isEdit.value || Boolean(selectedAgentVersionId.value))

function inheritedPermissionValue(category: string): AgentPermissionValue | undefined {
  const raw = inheritedPermissionValues(displayPreview.value)[category]
  return isPermissionValue(raw) ? raw : undefined
}

const resourceValidationError = computed(() =>
  computeResourceValidationError({
    ...payloadContext(),
    kind: form.kind,
    requiredEnvironmentCapabilities: form.required_environment_capabilities,
    canUseSecrets: canEditSecrets.value,
    inheritedPermission: inheritedPermissionValue,
    translate: (key, params) => t(key, params ?? {}),
  }),
)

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
const publishedAgentVersions = computed(() =>
  agentVersions.value.filter((version) => version.status === 'published'),
)
const parentVersionOptions = computed<SelectOption[]>(() =>
  buildParentVersionOptions(
    publishedAgentVersions.value,
    t('views.AgentEditorView.parent_version_none'),
    (version) => t('views.AgentEditorView.version_option', { version }),
    parentVersionId.value,
    basedOnParentNo.value,
    (version) => t('views.AgentEditorView.based_on_version', { version }),
  ),
)
const basedOnText = computed(() => {
  if (!isEdit.value) {
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (startMode.value !== 'existing' || !selectedAgent.value || version?.kind !== 'harness') return ''
    return t('views.AgentEditorView.based_on', { agent: selectedAgent.value.name, version: version.version_no })
  }
  if (basedOnParentNo.value == null) return ''
  const parentBelongsToAgent = agentVersions.value.some((version) => version.id === parentVersionId.value)
  if (!parentBelongsToAgent) {
    return t('views.AgentEditorView.based_on_version', { version: basedOnParentNo.value })
  }
  return t('views.AgentEditorView.based_on', { agent: form.name, version: basedOnParentNo.value })
})

const fieldErrors = computed(() => {
  const errors = computeFieldErrors(
    {
      submitted: submitted.value,
      publishAttempted: publishAttempted.value,
      isCreate: isCreate.value,
      kind: form.kind,
      name: form.name,
      description: form.description,
      slug: form.slug,
      prompt_template: form.prompt_template,
      model_backend_id: form.model_backend_id,
      input_schema_id: form.input_schema_id,
      output_schema_id: form.output_schema_id,
      template_id: form.template_id,
      harness: form.harness,
      model_class: form.model_class,
    },
    (key) => t(key),
  )
  const invalidCapability = form.required_environment_capabilities
    .split(/[\s,]+/)
    .map((part) => part.trim())
    .find((capability) => capability.length > 0 && !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(capability))
  return {
    ...errors,
    capabilities:
      submitted.value && invalidCapability
        ? t('views.AgentEditorView.capability_invalid', { capability: invalidCapability })
        : '',
  }
})
const hasFieldErrors = computed(() => Object.values(fieldErrors.value).some((message) => message.length > 0))

function backToPipelines(): void {
  void router.push({ name: 'pipeline-list' })
}

watch(parentVersionId, (id) => {
  if (isEdit.value) {
    if (!id) {
      basedOnParentNo.value = null
    } else {
      const version = agentVersions.value.find((item) => item.id === id)
      if (version) basedOnParentNo.value = version.version_no
    }
  }
  recomputeParentNewer()
})

const loadEditor = createAgentEditorLoader({
  isEdit,
  agentId,
  startMode,
  isHarness: () => form.kind === 'harness',
  modelBackends,
  schemas,
  agentVersions,
  draftVersionId,
  parentVersionId,
  basedOnParentNo,
  parentAgentId,
  parentAgentName,
  parentCheckError,
  parentCheckMessage,
  applyAgent,
  applyVersionConfig,
  applyVersionResources,
  loadSourceAgents,
  loadSourceExamples,
  ensureResourceCatalogs,
  loadPreview,
  recomputeParentNewer,
  loadParentContext,
  translate: (key) => t(key),
})
const { loading, error, fetched, load: reload } = useDataFetch<null>(loadEditor)
const ready = computed(() => !loading.value && !error.value && fetched.value)

const saveState = useAgentEditorSave({
  route,
  router,
  isEdit,
  isCreate,
  agentId,
  form,
  createdId,
  draftVersionId,
  parentVersionId,
  basedOnParentNo,
  parentAgentId,
  parentAgentName,
  agentVersions,
  submitted,
  publishAttempted,
  saving,
  publishing,
  submitError,
  publishedNotice,
  inheritanceNotice,
  hasFieldErrors,
  resourceValidationError,
  payloadContext,
  loadPreview,
  applyAgent,
  translate: (key, params) => t(key, params ?? {}),
})
const { submit, publishCurrent, saveHarnessDraft } = saveState
defineExpose({ saveHarnessDraft })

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
    resetSourceState()
    startMode.value =
      route.query.start_from === 'existing' || route.query.start_from === 'seeded' ? route.query.start_from : 'blank'
    if (fetched.value) void reload()
  },
)
</script>
