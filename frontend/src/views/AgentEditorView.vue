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
              <select
                id="agent-editor-kind"
                v-model="form.kind"
                :aria-label="$t('views.AgentEditorView.kind')"
                :disabled="isEdit"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm disabled:opacity-60"
                data-testid="agent-editor-kind"
              >
                <option value="harness">{{ $t('views.AgentEditorView.kind_harness') }}</option>
                <option value="inline_llm">{{ $t('views.AgentEditorView.kind_inline_llm') }}</option>
              </select>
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
            <select
              id="agent-editor-start-mode"
              v-model="startMode"
              :aria-label="$t('views.AgentEditorView.start_from')"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
              data-testid="agent-editor-start-mode"
            >
              <option value="blank">{{ $t('views.AgentEditorView.start_mode_blank') }}</option>
              <option value="existing">{{ $t('views.AgentEditorView.start_mode_existing') }}</option>
              <option value="seeded">{{ $t('views.AgentEditorView.start_mode_seeded') }}</option>
            </select>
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
              <select
                id="agent-editor-start-agent"
                v-model="selectedAgentId"
                :aria-label="$t('views.AgentEditorView.start_agent')"
                :disabled="sourceLoading"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                data-testid="agent-editor-start-agent"
              >
                <option value="">{{ $t('views.AgentEditorView.start_agent_placeholder') }}</option>
                <option v-for="agent in sourceAgents" :key="agent.id" :value="agent.id">{{ agent.name }}</option>
              </select>
            </div>
            <div>
              <label for="agent-editor-start-version" class="mb-1 block text-sm font-medium">
                {{ $t('views.AgentEditorView.start_version') }}
              </label>
              <select
                id="agent-editor-start-version"
                v-model="selectedAgentVersionId"
                :aria-label="$t('views.AgentEditorView.start_version')"
                :disabled="!selectedAgentId || sourceLoading"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                data-testid="agent-editor-start-version"
              >
                <option value="">{{ $t('views.AgentEditorView.start_version_placeholder') }}</option>
                <option v-for="version in publishedSourceVersions" :key="version.id" :value="version.id">
                  {{ $t('views.AgentEditorView.version_option', { version: version.version_no }) }}
                </option>
              </select>
            </div>
          </div>

          <div v-if="startMode === 'seeded'">
            <label for="agent-editor-start-example" class="mb-1 block text-sm font-medium">
              {{ $t('views.AgentEditorView.start_example') }}
            </label>
            <select
              id="agent-editor-start-example"
              v-model="selectedExampleId"
              :aria-label="$t('views.AgentEditorView.start_example')"
              :disabled="sourceLoading"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
              data-testid="agent-editor-start-example"
            >
              <option value="">{{ $t('views.AgentEditorView.start_example_placeholder') }}</option>
              <option v-for="example in sourceExamples" :key="example.id" :value="example.id">
                {{ example.name }}
              </option>
            </select>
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
              <select
                id="agent-editor-harness"
                v-model="form.harness"
                :aria-label="$t('views.AgentEditorView.harness')"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                data-testid="agent-editor-harness"
              >
                <option v-for="option in harnessOptions" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </select>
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
              <select
                id="agent-editor-parent-version"
                v-model="parentVersionId"
                :aria-label="$t('views.AgentEditorView.parent_version')"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                data-testid="agent-editor-parent-version"
              >
                <option value="">{{ $t('views.AgentEditorView.parent_version_none') }}</option>
                <option v-for="version in publishedAgentVersions" :key="version.id" :value="version.id">
                  {{ $t('views.AgentEditorView.version_option', { version: version.version_no }) }}
                </option>
              </select>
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

          <div class="space-y-3 rounded-lg border border-border p-3">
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
          </div>

          <div class="space-y-3 rounded-lg border border-border p-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.skills_files') }}</h3>
            <p class="text-xs text-muted-foreground">{{ $t('views.AgentEditorView.skills_files_help') }}</p>
            <AgentFileEditor v-model="fileOps" :inherited="inheritedFiles" />
          </div>

          <div class="space-y-3 rounded-lg border border-border p-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.mcp_servers') }}</h3>
            <p class="text-xs text-muted-foreground">{{ $t('views.AgentEditorView.mcp_servers_help') }}</p>
            <ErrorAlert
              v-if="mcpCatalogError"
              :message="mcpCatalogError"
              :retryable="false"
              data-testid="agent-editor-mcp-catalog-error"
            />
            <AgentMcpEditor v-model="mcpOps" :servers="mcpServers" :inherited="inheritedMcp" />
          </div>

          <div class="space-y-3 rounded-lg border border-border p-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.secret_references') }}</h3>
            <AgentSecretEditor
              v-model="secretOps"
              :inherited="inheritedSecrets"
              :can-use-secrets="canEditSecrets"
            />
          </div>

          <div class="space-y-3 rounded-lg border border-border p-3">
            <h3 class="text-sm font-semibold">{{ $t('views.AgentEditorView.tool_permissions') }}</h3>
            <AgentPermissionsEditor v-model="localPermissions" :preview="displayPreview" />
          </div>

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
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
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
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Textarea from '../components/ui/Textarea.vue'
import {
  findNewerPublishedParent,
  inheritedPermissionValues,
  provenanceOf,
  resolvedModelOf,
  type AgentPreviewView,
  type ResolvedFileEntry,
  type ResolvedMcpServerEntry,
  type ResolvedSecretRefEntry,
  type ResolvedSnippetEntry,
} from '../composables/useAgentInheritance'
import {
  filePathError,
  isMaskedSecretValue,
  isPermissionValue,
  isPermissionWidening,
  isValidCapability,
  normalizeAgentSecretReference,
  targetEnvVarError,
  type AgentFileOperation,
  type AgentMcpOperation,
  type AgentPermissionValue,
  type AgentSecretRefOperation,
  type AgentSnippetOperation,
} from '../composables/useAgentResources'

type AgentResponse = components['schemas']['AgentResponse']
type AgentCreate = components['schemas']['AgentCreate']
type AgentUpdate = components['schemas']['AgentUpdate']
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type AgentVersionCreate = components['schemas']['AgentVersionCreate']
type AgentVersionUpdate = components['schemas']['AgentVersionUpdate']
type LibraryPrimitive = components['schemas']['LibraryPrimitiveResponse']
type ModelBackendResponse = components['schemas']['ModelBackendResponse']
type SchemaResponse = components['schemas']['farna__api__routes__schemas__SchemaResponse']
type SnippetResponse = components['schemas']['SnippetResponse']
type McpServerResponse = components['schemas']['McpServerResponse']

interface SelectOption {
  value: string
  label: string
}

interface ParentNewerVersion {
  id: string
  version_no: number
  agentName?: string
}

interface ParentContext {
  agentId: string
  agentName: string
  versionId: string
  versions: AgentVersionResponse[]
}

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

const form = reactive({
  name: '',
  description: '',
  slug: '',
  kind: 'harness',
  harness: 'opencodev1',
  model_class: '',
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

const snippetOps = ref<AgentSnippetOperation[]>([])
const fileOps = ref<AgentFileOperation[]>([])
const mcpOps = ref<AgentMcpOperation[]>([])
const secretOps = ref<AgentSecretRefOperation[]>([])
const localPermissions = ref<Record<string, AgentPermissionValue | null>>({})
const snippetCatalog = ref<SnippetResponse[]>([])
const snippetCatalogError = ref<string | null>(null)
const mcpServers = ref<McpServerResponse[]>([])
const mcpCatalogError = ref<string | null>(null)
const previewData = ref<AgentPreviewView | null>(null)
const previewLoading = ref(false)
const previewError = ref<string | null>(null)
const previewIsBase = ref(false)
const previewVersionId = ref<string | null>(null)
const parentNewerVersion = ref<ParentNewerVersion | null>(null)
const parentContext = ref<ParentContext | null>(null)
const parentAgentId = ref<string | null>(null)
const parentAgentName = ref('')
const parentChecked = ref(false)
const parentCheckMessage = ref('')
const parentCheckError = ref(false)
const checkingParent = ref(false)
const rebasing = ref(false)
const inheritanceNotice = ref<string | null>(null)
const snippetCatalogLoaded = ref(false)
const mcpServersLoaded = ref(false)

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
const selectedAgent = computed(() => sourceAgents.value.find((agent) => agent.id === selectedAgentId.value) ?? null)
const publishedSourceVersions = computed(() => sourceVersions.value.filter((version) => version.status === 'published'))
const publishedAgentVersions = computed(() => agentVersions.value.filter((version) => version.status === 'published'))
const basedOnText = computed(() => {
  if (!isEdit.value) {
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (startMode.value !== 'existing' || !selectedAgent.value || !version) return ''
    return t('views.AgentEditorView.based_on', { agent: selectedAgent.value.name, version: version.version_no })
  }
  if (basedOnParentNo.value == null) return ''
  return t('views.AgentEditorView.based_on', { agent: form.name, version: basedOnParentNo.value })
})

const canEditAgent = computed(() => {
  const permission = isEdit.value ? 'agent.update' : 'agent.create'
  return planStore.userPermissions.includes(permission)
})
const canEditSecrets = computed(
  () => planStore.permissionsSource === 'server' && planStore.userPermissions.includes('secret.use'),
)
const showInheritanceSection = computed(() => isEdit.value || Boolean(selectedAgentVersionId.value))

const inheritanceParentLabel = computed(() => {
  if (!isEdit.value) {
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (startMode.value !== 'existing' || !selectedAgent.value || !version) return ''
    return `${selectedAgent.value.name} v${version.version_no}`
  }
  if (basedOnParentNo.value == null) return ''
  const parentIsOwnVersion = agentVersions.value.some((version) => version.id === parentVersionId.value)
  const parentName = parentAgentName.value || parentContext.value?.agentName || (parentIsOwnVersion ? form.name : '')
  if (!parentName) return t('views.AgentEditorView.parent_version_label', { version: basedOnParentNo.value })
  return `${parentName} v${basedOnParentNo.value}`
})

function markOriginParent<T extends { origin?: string }>(entries: T[] | undefined): T[] | undefined {
  if (!entries) return entries
  return entries.map((entry) => ({ ...entry, origin: 'parent' }))
}

function normaliseBasePreview(preview: AgentPreviewView): AgentPreviewView {
  const resolved = resolvedModelOf(preview)
  const provenance = provenanceOf(preview)
  const permissionExisting = new Map((provenance.permission ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const capabilityExisting = new Map((provenance.capability ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const snippetExisting = new Map((provenance.snippet ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const permission = Object.entries(resolved.permissions ?? {}).map(([targetKey, value]) => ({
    targetKey,
    value: String(value),
    origin: 'parent',
    versionId: permissionExisting.get(targetKey),
  }))
  const capability = (resolved.requiredEnvironmentCapabilities ?? []).map((targetKey) => ({
    targetKey: String(targetKey),
    origin: 'parent',
    versionId: capabilityExisting.get(String(targetKey)),
  }))
  const snippet = [
    ...(resolved.roleSnippets ?? []).map((entry) => ({
      field: 'role',
      targetKey: entry.targetKey,
      snippetId: entry.snippetId,
      snippetVersionId: entry.snippetVersionId,
      origin: 'parent',
      versionId: snippetExisting.get(entry.targetKey),
    })),
    ...(resolved.guidanceSnippets ?? []).map((entry) => ({
      field: 'guidance',
      targetKey: entry.targetKey,
      snippetId: entry.snippetId,
      snippetVersionId: entry.snippetVersionId,
      origin: 'parent',
      versionId: snippetExisting.get(entry.targetKey),
    })),
  ]
  const nextResolved = {
    ...resolved,
    roleSnippets: markOriginParent(resolved.roleSnippets),
    guidanceSnippets: markOriginParent(resolved.guidanceSnippets),
    files: markOriginParent(resolved.files),
    mcpServers: markOriginParent(resolved.mcpServers),
    secretRefs: markOriginParent(resolved.secretRefs),
  }
  const nextProvenance = { ...provenance, snippet, permission, capability, override: [], removed: [] }
  return {
    ...preview,
    resolved_json: { ...nextResolved, provenance: nextProvenance },
    provenance: nextProvenance,
  }
}

const displayPreview = computed<AgentPreviewView | null>(() => {
  if (!previewData.value) return null
  return previewIsBase.value ? normaliseBasePreview(previewData.value) : previewData.value
})

const inheritedSnippets = computed<ResolvedSnippetEntry[]>(() => {
  const resolved = resolvedModelOf(displayPreview.value)
  return [...(resolved.roleSnippets ?? []), ...(resolved.guidanceSnippets ?? [])].filter(
    (entry) => entry.origin === 'parent',
  )
})
const inheritedFiles = computed<ResolvedFileEntry[]>(() =>
  (resolvedModelOf(displayPreview.value).files ?? []).filter((entry) => entry.origin === 'parent'),
)
const inheritedMcp = computed<ResolvedMcpServerEntry[]>(() =>
  (resolvedModelOf(displayPreview.value).mcpServers ?? []).filter((entry) => entry.origin === 'parent'),
)
const inheritedSecrets = computed<ResolvedSecretRefEntry[]>(() =>
  (resolvedModelOf(displayPreview.value).secretRefs ?? []).filter((entry) => entry.origin === 'parent'),
)

const showParentCheck = computed(
  () =>
    isEdit.value
    && Boolean(parentVersionId.value)
    && !parentChecked.value
    && !parentNewerVersion.value
    && !parentContext.value,
)

function asPreview(data: unknown): AgentPreviewView | null {
  if (!data || typeof data !== 'object') return null
  const record = data as Record<string, unknown>
  if (!('resolved_json' in record) && !('provenance' in record)) return null
  return data as AgentPreviewView
}

async function loadPreview(targetAgentId: string, versionId: string, isBase = false): Promise<void> {
  previewVersionId.value = versionId
  previewIsBase.value = isBase
  previewLoading.value = true
  previewError.value = null
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}/versions/{version_id}/preview', {
      params: { path: { agent_id: targetAgentId, version_id: versionId } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    previewData.value = asPreview(response.data)
  } catch (err) {
    previewError.value = formatApiError(err)
    previewData.value = null
  } finally {
    previewLoading.value = false
  }
}

function refreshPreview(): void {
  const versionId = previewVersionId.value
  if (!versionId) return
  if (isEdit.value || draftVersionId.value) {
    void loadPreview(agentId.value, versionId, previewIsBase.value)
    return
  }
  void loadPreview(selectedAgentId.value, versionId, previewIsBase.value)
}

async function loadSnippetCatalog(): Promise<void> {
  if (snippetCatalogLoaded.value) return
  snippetCatalogError.value = null
  try {
    const response = await api.GET('/api/v1/snippets', { params: { query: { limit: 100 } } })
    if (response.error) throw new Error(formatApiError(response.error))
    const items = response.data?.items
    snippetCatalog.value = Array.isArray(items) ? (items as SnippetResponse[]) : []
    snippetCatalogLoaded.value = true
  } catch (err) {
    snippetCatalogError.value = formatApiError(err)
  }
}

async function loadMcpServers(): Promise<void> {
  if (mcpServersLoaded.value) return
  mcpCatalogError.value = null
  try {
    const response = await api.GET('/api/v1/mcp-servers', { params: { query: { page: 1, page_size: 100 } } })
    if (response.error) throw new Error(formatApiError(response.error))
    const items = response.data?.items
    mcpServers.value = Array.isArray(items) ? (items as McpServerResponse[]) : []
    mcpServersLoaded.value = true
  } catch (err) {
    mcpCatalogError.value = formatApiError(err)
  }
}

async function ensureResourceCatalogs(): Promise<void> {
  await Promise.all([loadSnippetCatalog(), loadMcpServers()])
}

function setParentNewerFromVersions(
  agentName: string,
  versions: AgentVersionResponse[],
  currentParentVersionNo: number | null,
): void {
  const newer = findNewerPublishedParent(versions, currentParentVersionNo)
  if (newer && newer.id && newer.version_no != null) {
    parentNewerVersion.value = {
      id: newer.id,
      version_no: newer.version_no,
      agentName,
    }
  } else {
    parentNewerVersion.value = null
  }
}

function recomputeParentNewer(): void {
  const parentId = parentVersionId.value
  if (!parentId) {
    parentNewerVersion.value = null
    return
  }
  const ownParent = agentVersions.value.find((version) => version.id === parentId)
  if (ownParent) {
    parentChecked.value = true
    setParentNewerFromVersions(form.name, agentVersions.value, ownParent.version_no)
    return
  }
  const context = parentContext.value
  if (context && context.versions.some((version) => version.id === parentId)) {
    const parent = context.versions.find((version) => version.id === parentId)!
    parentChecked.value = true
    setParentNewerFromVersions(context.agentName, context.versions, parent.version_no)
    return
  }
  if (!isEdit.value) {
    const sourceParent = sourceVersions.value.find((version) => version.id === parentId)
    if (sourceParent) {
      parentChecked.value = true
      setParentNewerFromVersions(parentAgentName.value, sourceVersions.value, sourceParent.version_no)
      return
    }
  }
  parentNewerVersion.value = null
}

async function fetchAllParentVersions(targetAgentId: string): Promise<AgentVersionResponse[]> {
  const items: AgentVersionResponse[] = []
  let cursor: string | null = null
  for (let page = 0; page < 50; page += 1) {
    const query: { limit: number; cursor?: string } = { limit: 100 }
    if (cursor) query.cursor = cursor
    const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
      params: {
        path: { agent_id: targetAgentId },
        query,
      },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    const batch = (response.data?.items ?? []) as AgentVersionResponse[]
    items.push(...batch)
    if (!response.data?.has_more) break
    const nextCursor: string | null = response.data?.next_cursor ?? null
    if (!nextCursor || nextCursor === cursor) break
    cursor = nextCursor
  }
  return items
}

async function loadParentContext(
  versionIdParent: string,
  targetAgentId: string,
  targetAgentName: string,
): Promise<AgentVersionResponse | null> {
  const versions = await fetchAllParentVersions(targetAgentId)
  const parentVersion = versions.find((version) => version.id === versionIdParent) ?? null
  if (!parentVersion) {
    parentContext.value = null
    return null
  }
  parentContext.value = {
    agentId: targetAgentId,
    agentName: targetAgentName,
    versionId: versionIdParent,
    versions,
  }
  recomputeParentNewer()
  return parentVersion
}

async function checkParentUpdates(): Promise<void> {
  if (checkingParent.value) return
  const parentId = parentVersionId.value
  if (!isEdit.value || !parentId) return
  checkingParent.value = true
  parentCheckMessage.value = ''
  parentCheckError.value = false
  try {
    if (parentAgentId.value) {
      const name = parentAgentName.value || parentAgentId.value.slice(0, 8)
      const parentVersion = await loadParentContext(parentId, parentAgentId.value, name)
      if (!parentVersion) {
        parentCheckMessage.value = t('views.AgentEditorView.parent_not_resolved')
      } else if (!parentNewerVersion.value) {
        parentCheckMessage.value = t('views.AgentEditorView.no_newer_parent')
      }
      return
    }
    let resolved = false
    for (let page = 1; page <= 50 && !resolved; page += 1) {
      const agentsResponse = await api.GET('/api/v1/agents', { params: { query: { page, page_size: 100 } } })
      if (agentsResponse.error) throw new Error(formatApiError(agentsResponse.error))
      const candidates = agentsResponse.data?.items ?? []
      if (candidates.length === 0) break
      for (const candidate of candidates) {
        if (candidate.id === agentId.value) continue
        let versions: AgentVersionResponse[]
        try {
          versions = await fetchAllParentVersions(candidate.id)
        } catch {
          continue
        }
        const parentVersion = versions.find((version) => version.id === parentId)
        if (!parentVersion) continue
        parentAgentId.value = candidate.id
        parentAgentName.value = candidate.name
        parentContext.value = {
          agentId: candidate.id,
          agentName: candidate.name,
          versionId: parentId,
          versions,
        }
        parentChecked.value = true
        setParentNewerFromVersions(candidate.name, versions, parentVersion.version_no ?? null)
        if (!parentNewerVersion.value) {
          parentCheckMessage.value = t('views.AgentEditorView.no_newer_parent')
        }
        resolved = true
        break
      }
      const total = agentsResponse.data?.total ?? candidates.length
      if (page * 100 >= total) break
    }
    if (!resolved) {
      parentCheckMessage.value = t('views.AgentEditorView.parent_not_resolved')
    }
  } catch (err) {
    parentCheckError.value = true
    parentCheckMessage.value = formatApiError(err)
  } finally {
    checkingParent.value = false
  }
}

async function rebaseOntoNewerParent(): Promise<void> {
  const newer = parentNewerVersion.value
  if (!newer || rebasing.value) return
  if (!canEditAgent.value) return
  submitError.value = null
  inheritanceNotice.value = null
  if (!isEdit.value) {
    selectedAgentVersionId.value = newer.id
    parentVersionId.value = newer.id
    basedOnParentNo.value = newer.version_no
    parentNewerVersion.value = null
    inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
      version: newer.version_no,
    })
    return
  }
  rebasing.value = true
  try {
    const id = agentId.value
    const existingDraftId = draftVersionId.value
    if (existingDraftId) {
      const body = versionUpdateBody({ omitSecretRefs: true })
      body.parent_version_id = newer.id
      const { error: err } = await api.PATCH('/api/v1/agents/{agent_id}/versions/{version_id}', {
        params: { path: { agent_id: id, version_id: existingDraftId } },
        body,
      })
      if (err) {
        submitError.value = formatApiError(err)
        return
      }
      parentVersionId.value = newer.id
      basedOnParentNo.value = newer.version_no
      parentNewerVersion.value = null
        agentVersions.value = agentVersions.value.map((version) =>
        version.id === existingDraftId
          ? {
              ...version,
              parent_version_id: newer.id,
              parent_version_no: newer.version_no,
              parent_agent_id: parentAgentId.value,
              parent_agent_name: parentAgentName.value || null,
            }
          : version,
      )
      inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
        version: newer.version_no,
      })
      await loadPreview(id, existingDraftId, false)
      return
    }
    const body = versionCreateBody()
    body.parent_version_id = newer.id
    const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: id } },
      body,
    })
    if (err) {
      submitError.value = formatApiError(err)
      return
    }
    if (!data?.id) {
      submitError.value = t('views.AgentEditorView.create_failed')
      return
    }
    draftVersionId.value = data.id
    parentVersionId.value = newer.id
    basedOnParentNo.value = newer.version_no
    parentNewerVersion.value = null
    agentVersions.value = [data, ...agentVersions.value.filter((version) => version.id !== data.id)]
    inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
      version: newer.version_no,
    })
    await loadPreview(id, data.id, false)
  } catch (err) {
    submitError.value = formatApiError(err)
  } finally {
    rebasing.value = false
  }
}

function applyVersionResources(version: AgentVersionResponse): void {
  snippetOps.value = (version.snippets ?? []).map((row) => ({
    mode: (row.mode as AgentSnippetOperation['mode']) || 'include',
    target_key: row.target_key,
    snippet_version_id: row.snippet_version_id ?? null,
    ordinal: row.ordinal ?? 0,
  }))
  fileOps.value = (version.files ?? []).map((row) => ({
    path: row.path,
    mode: (row.mode as AgentFileOperation['mode']) || 'include',
    content: row.content ?? null,
    sha256: row.sha256 ?? null,
  }))
  mcpOps.value = (version.mcp_servers ?? []).map((row) => ({
    mcp_server_id: row.mcp_server_id,
    mode: (row.mode as AgentMcpOperation['mode']) || 'include',
    tools_hash: row.tools_hash ?? null,
    allowed_tools: row.allowed_tools ?? null,
  }))
  secretOps.value = (version.secret_refs ?? []).map((row) => ({
    env_var: row.env_var,
    mode: (row.mode as AgentSecretRefOperation['mode']) || 'include',
    secret_key: row.secret_key ?? null,
    purpose: row.purpose ?? null,
  }))
  const nextPermissions: Record<string, AgentPermissionValue | null> = {}
  for (const [key, value] of Object.entries(version.permissions_json ?? {})) {
    if (value === null) nextPermissions[key] = null
    else if (isPermissionValue(value)) nextPermissions[key] = value
  }
  localPermissions.value = nextPermissions
}

function resetResourceState(): void {
  snippetOps.value = []
  fileOps.value = []
  mcpOps.value = []
  secretOps.value = []
  localPermissions.value = {}
  previewData.value = null
  previewLoading.value = false
  previewError.value = null
  previewIsBase.value = false
  previewVersionId.value = null
  parentNewerVersion.value = null
  parentContext.value = null
  parentAgentId.value = null
  parentAgentName.value = ''
  parentChecked.value = false
  parentCheckMessage.value = ''
  parentCheckError.value = false
  checkingParent.value = false
  rebasing.value = false
  inheritanceNotice.value = null
}

function cleanPermissions(): Record<string, AgentPermissionValue | null> {
  const result: Record<string, AgentPermissionValue | null> = {}
  for (const [key, value] of Object.entries(localPermissions.value)) {
    result[key] = value === null ? null : value
  }
  return result
}

function cleanSnippetOps(): AgentSnippetOperation[] {
  return snippetOps.value.map((op, index) => ({
    mode: op.mode,
    target_key: op.target_key.trim(),
    snippet_version_id: op.mode === 'remove' ? null : op.snippet_version_id,
    ordinal: index,
  }))
}

function cleanFileOps(): AgentFileOperation[] {
  return fileOps.value.map((op) => ({
    path: op.path.trim(),
    mode: op.mode,
    content: op.mode === 'remove' ? null : op.content,
    sha256: null,
  }))
}

function cleanMcpOps(): AgentMcpOperation[] {
  return mcpOps.value.map((op) => ({
    mcp_server_id: op.mcp_server_id,
    mode: op.mode,
    tools_hash: op.mode === 'remove' ? null : op.tools_hash,
    allowed_tools: op.mode === 'remove' ? null : op.allowed_tools,
  }))
}

function cleanSecretOps(): AgentSecretRefOperation[] {
  return secretOps.value.map((op) => ({
    env_var: op.env_var.trim().toUpperCase(),
    mode: op.mode,
    secret_key: op.mode === 'remove' ? null : op.secret_key,
    purpose: op.purpose ?? null,
  }))
}

function inheritedPermissionValue(category: string): AgentPermissionValue | undefined {
  const raw = inheritedPermissionValues(displayPreview.value)[category]
  return isPermissionValue(raw) ? raw : undefined
}

const resourceValidationError = computed(() => {
  if (form.kind !== 'harness') return ''
  const capabilityInvalid = splitCapabilities(form.required_environment_capabilities).find(
    (capability) => !isValidCapability(capability),
  )
  if (capabilityInvalid) {
    return t('views.AgentEditorView.capability_invalid', { capability: capabilityInvalid })
  }
  const seenFiles = new Set<string>()
  for (const op of fileOps.value) {
    const path = op.path.trim()
    const code = filePathError(path)
    if (code) return t(`components.agents.AgentFileEditor.${code}`)
    const key = path.toLowerCase()
    if (seenFiles.has(key)) return t('components.agents.AgentFileEditor.path_duplicate')
    seenFiles.add(key)
    if (op.mode !== 'remove' && !(op.content ?? '').trim()) {
      return t('components.agents.AgentFileEditor.content_required')
    }
  }
  const seenSnippetTargets = new Set<string>()
  for (const op of snippetOps.value) {
    const target = op.target_key.trim()
    if (!target) return t('components.agents.AgentSnippetEditor.error_select_snippet')
    if (seenSnippetTargets.has(target)) {
      return t('components.agents.AgentSnippetEditor.error_duplicate_target')
    }
    seenSnippetTargets.add(target)
    if (op.mode !== 'remove' && !op.snippet_version_id) {
      return t('components.agents.AgentSnippetEditor.error_select_snippet')
    }
  }
  const seenMcp = new Set<string>()
  for (const op of mcpOps.value) {
    if (seenMcp.has(op.mcp_server_id)) {
      return t('components.agents.AgentMcpEditor.error_duplicate')
    }
    seenMcp.add(op.mcp_server_id)
  }
  if (canEditSecrets.value) {
    const seenEnv = new Set<string>()
    for (const op of secretOps.value) {
      const envName = op.env_var.trim().toUpperCase()
      const envError = targetEnvVarError(envName)
      if (envError) return t(`components.agents.AgentSecretEditor.${envError}`)
      if (seenEnv.has(envName)) return t('components.agents.AgentSecretEditor.error_duplicate')
      seenEnv.add(envName)
      if (op.mode !== 'remove') {
        const key = op.secret_key ?? ''
        const masked = /^\u2022+$/.test(key)
        if (!masked && normalizeAgentSecretReference(key) === null) {
          return t('components.agents.AgentSecretEditor.reference_invalid')
        }
      }
    }
  }
  if ('*' in localPermissions.value && Object.keys(localPermissions.value).length > 1) {
    return t('components.agents.AgentPermissionsEditor.wildcard_combined_error')
  }
  for (const [category, value] of Object.entries(localPermissions.value)) {
    if (value === null) {
      const inherited = inheritedPermissionValue(category)
      if (inherited === 'ask' || inherited === 'deny') {
        return t('components.agents.AgentPermissionsEditor.widening_error', {
          category,
          inherited,
          value: 'remove',
        })
      }
      continue
    }
    const inherited = inheritedPermissionValue(category)
    if (isPermissionWidening(inherited, value)) {
      return t('components.agents.AgentPermissionsEditor.widening_error', {
        category,
        inherited,
        value,
      })
    }
  }
  return ''
})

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

function resetForm(): void {
  form.name = ''
  form.description = ''
  form.slug = ''
  form.kind = 'harness'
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
  originalSchemas.input_schema_id = null
  originalSchemas.output_schema_id = null
  createdId.value = null
  draftVersionId.value = null
  resetResourceState()
}

function clearSourceSelection(): void {
  resetForm()
  parentVersionId.value = ''
  basedOnParentNo.value = null
  startFromLibraryId.value = null
}

const MAX_SLUG_LENGTH = 64

function slugify(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, MAX_SLUG_LENGTH)
    .replace(/-+$/, '')
}

function normalizedSlug(): string | null {
  const typed = form.slug.trim()
  if (typed) return typed
  const derived = slugify(form.name)
  return derived.length > 0 ? derived : null
}

const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/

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
}

function applySourceVersion(): void {
  const agent = selectedAgent.value
  const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
  if (!agent || !version) {
    clearSourceSelection()
    return
  }
  form.name = t('views.AgentEditorView.copy_name', { name: agent.name })
  form.description = agent.description ?? ''
  form.slug = ''
  form.kind = version.kind
  applyVersionConfig(version)
  if (version.prompt_template == null) form.prompt_template = agent.prompt_template
  if (!version.model_backend_id && agent.model_backend_id) form.model_backend_id = agent.model_backend_id
  if (!version.input_schema_id && agent.input_schema_id) form.input_schema_id = agent.input_schema_id
  if (!version.output_schema_id && agent.output_schema_id) form.output_schema_id = agent.output_schema_id
  parentVersionId.value = version.id
  basedOnParentNo.value = version.version_no
  parentAgentId.value = agent.id
  parentAgentName.value = agent.name
  startFromLibraryId.value = null
  if (form.kind === 'harness' && selectedAgentId.value) {
    void ensureResourceCatalogs()
    void loadPreview(selectedAgentId.value, version.id, true)
  }
}

function applySourceExample(): void {
  const example = sourceExamples.value.find((item) => item.id === selectedExampleId.value)
  if (!example) {
    clearSourceSelection()
    return
  }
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
  resetResourceState()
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
          applyVersionResources(draft)
          parentVersionId.value = draft.parent_version_id ?? ''
          basedOnParentNo.value = draft.parent_version_no ?? null
          parentAgentId.value = draft.parent_agent_id ?? null
          parentAgentName.value = draft.parent_agent_name ?? ''
        } else {
          const current = agentVersions.value.find((version) => version.id === agentResp.data.current_version_id)
          if (current) {
            applyVersionConfig(current)
            parentVersionId.value = current.id
            basedOnParentNo.value = current.version_no
            parentAgentId.value = agentId.value
            parentAgentName.value = agentResp.data.name
          } else {
            parentVersionId.value = agentResp.data.current_version_id ?? ''
            basedOnParentNo.value = null
            parentAgentId.value = null
            parentAgentName.value = ''
          }
        }
        await ensureResourceCatalogs()
        if (draft) {
          await loadPreview(agentId.value, draft.id, false)
        } else if (agentResp.data.current_version_id) {
          await loadPreview(agentId.value, agentResp.data.current_version_id, true)
        }
        recomputeParentNewer()
        if (draft && parentAgentId.value && parentAgentId.value !== agentId.value && parentVersionId.value) {
          try {
            await loadParentContext(parentVersionId.value, parentAgentId.value, parentAgentName.value)
          } catch (err) {
            parentCheckError.value = true
            parentCheckMessage.value = formatApiError(err)
          }
        }
      }
    } else if (startMode.value === 'existing') {
      await loadSourceAgents()
    } else {
      if (startMode.value === 'seeded') await loadSourceExamples()
      await ensureResourceCatalogs()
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
    createdId.value = null
    draftVersionId.value = null
    parentVersionId.value = ''
    basedOnParentNo.value = null
    agentVersions.value = []
    resetResourceState()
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
      capabilities: '',
    }
  }
  const derivedSlug = normalizedSlug()
  const slugError =
    derivedSlug === null || (derivedSlug.length <= MAX_SLUG_LENGTH && SLUG_RE.test(derivedSlug))
      ? ''
      : t('views.AgentEditorView.slug_invalid')
  const publishOnly = publishAttempted.value && form.kind === 'harness'
  const invalidCapability = splitCapabilities(form.required_environment_capabilities).find(
    (capability) => !isValidCapability(capability),
  )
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
    capabilities: invalidCapability
      ? t('views.AgentEditorView.capability_invalid', { capability: invalidCapability })
      : '',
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
    slug: normalizedSlug(),
  }
  if (startFromLibraryId.value) body.library_id = startFromLibraryId.value
  return body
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
    slug: normalizedSlug(),
  }
  // Only send a schema id that actually changed (see originalSchemas).
  if ((form.input_schema_id ?? null) !== originalSchemas.input_schema_id) {
    body.input_schema_id = form.input_schema_id ?? null
  }
  if ((form.output_schema_id ?? null) !== originalSchemas.output_schema_id) {
    body.output_schema_id = form.output_schema_id ?? null
  }
  return body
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
    permissions_json: cleanPermissions(),
    snippets: cleanSnippetOps(),
    files: cleanFileOps(),
    mcp_servers: cleanMcpOps(),
  }
  if (canEditSecrets.value) {
    const explicitSecrets = cleanSecretOps().filter(
      (op) => op.mode === 'remove' || !isMaskedSecretValue(op.secret_key),
    )
    if (explicitSecrets.length > 0) body.secret_refs = explicitSecrets
  }
  if (parentVersionId.value) body.parent_version_id = parentVersionId.value
  return body
}

function versionUpdateBody(options: { omitSecretRefs?: boolean } = {}): AgentVersionUpdate {
  const created = versionCreateBody()
  const body: AgentVersionUpdate = {
    parent_version_id: parentVersionId.value || null,
    harness: created.harness,
    model_class: created.model_class,
    model_backend_id: created.model_backend_id,
    prompt_template: created.prompt_template,
    agent_commands: created.agent_commands,
    required_environment_capabilities: created.required_environment_capabilities,
    input_schema_id: created.input_schema_id,
    output_schema_id: created.output_schema_id,
    permissions_json: created.permissions_json,
    snippets: created.snippets,
    files: created.files,
    mcp_servers: created.mcp_servers,
  }
  if (canEditSecrets.value && !options.omitSecretRefs) body.secret_refs = cleanSecretOps()
  return body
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
    const savedId = data?.id ?? draftVersionId.value
    void loadPreview(id, savedId, false)
    return savedId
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
  void loadPreview(id, data.id, false)
  return data.id
}

async function submit(): Promise<void> {
  submitted.value = true
  publishAttempted.value = false
  submitError.value = null
  publishedNotice.value = null
  inheritanceNotice.value = null
  if (hasFieldErrors.value) {
    submitError.value = t('views.AgentEditorView.validation_failed')
    return
  }
  if (resourceValidationError.value) {
    submitError.value = resourceValidationError.value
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
  inheritanceNotice.value = null
  if (hasFieldErrors.value) {
    submitError.value = t('views.AgentEditorView.validation_failed')
    return
  }
  if (resourceValidationError.value) {
    submitError.value = resourceValidationError.value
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
    parentAgentId.value = agentId.value
    parentAgentName.value = form.name
    agentVersions.value = [data, ...agentVersions.value.filter((version) => version.id !== data.id)]
    void loadPreview(id, data.id, true)
    const notice = t('views.AgentEditorView.publish_success', {
      version: data.version_no,
      digest: data.bundle_digest || data.resolved_digest || t('common.not_available'),
    })
    if (isCreate.value) {
      const digest = data.bundle_digest || data.resolved_digest || ''
      await router.replace({
        name: 'agent-versions',
        params: { id },
        query: {
          published: String(data.version_no),
          ...(digest ? { digest } : {}),
        },
      })
      return
    }
    publishedNotice.value = notice
  } catch (err) {
    submitError.value = formatApiError(err)
  } finally {
    saving.value = false
    publishing.value = false
  }
}
</script>
