<template>
  <FeatureGate feature-name="model_backend_management" show-disabled>
    <div class="page-wide">
      <PageHeader :title="$t('views.AdminModelBackendsView.model_backends')" :subtitle="$t('views.AdminModelBackendsView.manage_llm_backend_connections_and_credentials')">
        <template #right>
          <Button class="border-primary/30 hover:border-primary/60" data-testid="admin-model-backends-add" @click="openAddForm">
            {{ $t('views.AdminModelBackendsView.add_model_backend') }}
          </Button>
        </template>
      </PageHeader>

      <TableSkeleton
        v-if="loading"
        :columns="8"
        :rows="5"
        :aria-label="$t('common.loading')"
        data-testid="admin-model-backends-loading"
      />

      <ErrorAlert v-else-if="error" :message="error" :on-retry="loadBackends" />

      <template v-else>
        <DataCard
          v-if="formMode === 'create'"
          heading-level="h2"
          padding="lg"
          :title="$t('views.AdminModelBackendsView.new_model_backend')"
        >
          <ErrorAlert
            v-if="presetsError"
            compact
            class="mb-4"
            :message="presetsError"
            :on-retry="loadPresets"
            data-testid="admin-model-backends-presets-error"
          />
          <div v-if="presets.length > 0 && !selectedPresetId && !manualMode" class="mb-6">
            <h3 class="mb-1 text-sm font-medium">{{ $t('views.AdminModelBackendsView.preset_picker_title') }}</h3>
            <p class="mb-3 text-sm text-muted-foreground">{{ $t('views.AdminModelBackendsView.preset_picker_description') }}</p>
            <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <button
                v-for="preset in presets"
                :key="preset.id"
                type="button"
                class="flex flex-col items-start rounded-lg border border-input bg-card p-3 text-left transition-colors hover:border-primary/60 hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                :data-testid="`admin-model-backends-preset-${preset.id}`"
                @click="applyPreset(preset)"
              >
                <span class="text-sm font-medium">{{ preset.display_name }}</span>
                <span class="mt-1 text-xs text-muted-foreground">{{ preset.default_model_id }}</span>
              </button>
            </div>
            <div class="mt-3 flex items-center gap-2">
              <span class="text-xs text-muted-foreground" aria-hidden="true">—</span>
              <Button
                variant="secondary-text"
                size="sm"
                class="text-xs underline underline-offset-2"
                data-testid="admin-model-backends-manual-entry-toggle"
                @click="setManualMode(true)"
              >
                {{ $t('views.AdminModelBackendsView.preset_manual_entry') }}
              </Button>
            </div>
          </div>
          <div v-if="manualMode" class="mb-6">
            <Button
              variant="secondary-text"
              size="sm"
              class="text-xs underline underline-offset-2"
              data-testid="admin-model-backends-back-to-presets"
              @click="setManualMode(false)"
            >
              {{ $t('views.AdminModelBackendsView.preset_back_to_presets') }}
            </Button>
          </div>
          <div v-if="selectedPreset" class="mb-4 rounded-lg border border-primary/20 bg-primary/5 p-3">
            <div class="flex items-center justify-between">
              <div>
                <span class="text-sm font-medium text-primary-text">{{ selectedPreset.display_name }}</span>
                <span class="ml-2 text-xs text-muted-foreground">{{ selectedPreset.default_model_id }}</span>
              </div>
              <Button
                variant="secondary-text"
                size="sm"
                class="text-xs underline underline-offset-2"
                data-testid="admin-model-backends-preset-clear"
                @click="clearPreset()"
              >
                {{ $t('views.AdminModelBackendsView.preset_clear') }}
              </Button>
            </div>
            <p class="mt-1 text-xs text-muted-foreground">{{ selectedPreset.description }}</p>
            <a
              v-if="safePresetDocsUrl"
              :href="safePresetDocsUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="mt-2 inline-flex items-center gap-1 text-xs text-primary-text hover:underline"
              data-testid="admin-model-backends-preset-docs-link"
            >
              {{ $t('views.AdminModelBackendsView.preset_get_api_key') }}
              <span aria-hidden="true">&rarr;</span>
            </a>
            <span v-else class="mt-2 inline-flex items-center gap-1 text-xs text-muted-foreground">
              {{ $t('views.AdminModelBackendsView.preset_get_api_key') }}
            </span>
            <p class="mt-2 text-xs text-muted-foreground">{{ $t('views.AdminModelBackendsView.preset_selected_description') }}</p>
          </div>
          <form @submit.prevent="createBackend">
            <ModelBackendFormFields
              mode="create"
              :form-data="formData"
              :provider-options="providerOptions"
              :show-base-url="showBaseUrl"
              name-testid="admin-model-backends-name-input"
              display-name-testid="admin-model-backends-display-name-input"
              provider-testid="admin-model-backends-provider-select"
              model-id-testid="admin-model-backends-model-id-input"
              base-url-testid="admin-model-backends-base-url-input"
              allow-insecure-http-testid="admin-model-backends-allow-insecure-http"
              api-key-testid="admin-model-backends-api-key-input"
              api-key-reveal-testid="admin-model-backends-api-key-reveal"
              default-params-testid="admin-model-backends-params-input"
              visibility-testid="admin-model-backends-visibility-select"
              @update="patchForm"
            />
            <div v-if="formError" class="mt-4 text-sm text-destructive">{{ formError }}</div>
            <div class="mt-4 flex items-center gap-2">
              <Button :disabled="!canSubmitCreate" type="submit" data-testid="admin-model-backends-submit">
                {{ saving ? $t('views.AdminModelBackendsView.creating') : $t('views.AdminModelBackendsView.create') }}
              </Button>
              <Button
                variant="secondary"
                data-testid="admin-model-backends-cancel"
                @click="closeForm"
              >
                {{ $t('views.AdminModelBackendsView.cancel') }}
              </Button>
            </div>
          </form>
        </DataCard>

        <EmptyState
          v-if="nativeBackends.length === 0 && previewBackends.length === 0"
          :title="$t('views.AdminModelBackendsView.no_model_backends_configured')"
          :description="$t('views.AdminModelBackendsView.no_backends_description')"
        />

        <div v-else class="table-wrapper">
          <table class="w-full text-left text-sm">
            <thead>
              <tr>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.name') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.provider') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.model_id') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.display_name') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.credentials') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.visibility') }}</th>
                <th class="table-header table-cell-numeric">{{ $t('views.AdminModelBackendsView.pipelines') }}</th>
                <th class="table-header table-cell-numeric">{{ $t('views.AdminModelBackendsView.actions') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr
                v-for="backend in nativeBackends"
                :key="backend.id"
                class="hover:bg-muted/30 transition-colors"
                :data-testid="`model-backend-row-${backend.id}`"
              >
                <td class="table-cell font-medium">{{ backend.name }}</td>
                <td class="table-cell">
                  <span class="rounded-full bg-primary/10 px-2.5 py-0.5 text-xs font-medium text-primary-text">
                    {{ backend.provider }}
                  </span>
                </td>
                <td class="table-cell font-mono text-xs">{{ backend.model_id }}</td>
                <td class="table-cell text-muted-foreground">{{ backend.display_name || '\u2014' }}</td>
                <td class="table-cell">
                  <span
                    class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium"
                    :class="backend.has_credentials ? 'bg-success/10 text-success-text' : 'bg-muted text-muted-foreground'"
                  >
                    <span
                      aria-hidden="true"
                      class="h-1.5 w-1.5 rounded-full"
                      :class="backend.has_credentials ? 'bg-success' : 'bg-muted-foreground'"
                    />
                    {{ backend.has_credentials ? $t('views.AdminModelBackendsView.configured') : $t('views.AdminModelBackendsView.missing') }}
                  </span>
                </td>
                <td class="table-cell text-xs text-muted-foreground">
                  {{ visibilityLabel(backend.visibility) }}
                </td>
                <td class="table-cell-numeric">
                  <Button
                    v-if="pipelineCount(backend) > 0"
                    variant="secondary-text"
                    size="sm"
                    class="min-w-6 px-2 py-1 text-xs underline underline-offset-2"
                    :aria-label="$t('views.AdminModelBackendsView.view_pipelines_for', { name: backend.name })"
                    :data-testid="`admin-model-backends-pipelines-count-${backend.id}`"
                    @click="openRefsDialog(backend)"
                  >
                    {{ pipelineCount(backend) }}
                  </Button>
                  <span
                    v-else
                    class="text-muted-foreground"
                    :data-testid="`admin-model-backends-pipelines-count-${backend.id}`"
                  >0</span>
                </td>
                <td class="table-cell-numeric">
                  <MenuButton
                    :open="actionMenuForId === backend.id"
                    aria-haspopup="menu"
                    stop-propagation
                    panel-placement="anchored"
                    class="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
                    panel-class="z-50 w-44 rounded-lg border border-border bg-card py-1 shadow-lg"
                    :panel-label="$t('views.AdminModelBackendsView.actions_for', { name: backend.name })"
                    :aria-label="$t('views.AdminModelBackendsView.actions_for', { name: backend.name })"
                    data-testid="admin-model-backends-action-menu"
                    @update:open="onActionMenuOpen(backend, $event)"
                  >
                    <template #trigger>
                      <MoreVertical class="h-3.5 w-3.5" aria-hidden="true" />
                    </template>
                    <template #panel="{ close }">
                      <MenuItem class="flex w-full items-center px-3 py-2 text-left text-sm hover:bg-accent" data-testid="admin-model-backends-menu-edit" @click="runRowAction(close, () => openEditForm(backend))"> <!-- NOSONAR (Web:MouseEventWithoutKeyboardEquivalentCheck): MenuItem renders a native button role=menuitem and handles Enter/Space activation internally; @click listens to its emitted activation, not a raw mouse handler. -->
                        {{ $t('views.AdminModelBackendsView.edit_action') }}
                      </MenuItem>
                      <MenuItem class="flex w-full items-center px-3 py-2 text-left text-sm text-destructive hover:bg-accent" data-testid="admin-model-backends-menu-delete" @click="runRowAction(close, () => confirmDelete(backend))"> <!-- NOSONAR (Web:MouseEventWithoutKeyboardEquivalentCheck): MenuItem renders a native button role=menuitem and handles Enter/Space activation internally; @click listens to its emitted activation, not a raw mouse handler. -->
                        {{ $t('views.AdminModelBackendsView.delete_action') }}
                      </MenuItem>
                    </template>
                  </MenuButton>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <details v-if="previewBackends.length > 0" class="rounded-lg border bg-card" data-testid="model-backends-preview-section">
          <summary class="cursor-pointer px-4 py-3 text-sm font-medium text-muted-foreground hover:text-foreground" data-testid="model-backends-preview-summary">
            {{ $t('views.AdminModelBackendsView.preview_model_backends_count', { count: previewBackends.length }, previewBackends.length) }}
          </summary>
          <div class="table-wrapper">
          <table class="w-full text-left text-sm">
            <thead>
              <tr>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.name') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.provider') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.model_id') }}</th>
                <th class="table-header">{{ $t('views.AdminModelBackendsView.tier') }}</th>
                <th class="table-header table-cell-numeric">{{ $t('views.AdminModelBackendsView.pipelines') }}</th>
                <th class="table-header table-cell-numeric">{{ $t('views.AdminModelBackendsView.actions') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr
                v-for="backend in previewBackends"
                :key="backend.id"
                class="hover:bg-muted/30 transition-colors"
                :data-testid="`model-backend-row-${backend.id}`"
              >
                <td class="table-cell font-medium">{{ backend.name }}</td>
                <td class="table-cell">
                  <span class="rounded-full bg-primary/10 px-2.5 py-0.5 text-xs font-medium text-primary-text">
                    {{ backend.provider }}
                  </span>
                </td>
                <td class="table-cell font-mono text-xs">{{ backend.model_id }}</td>
                <td class="table-cell">
                  <span class="badge badge-context-amber text-xs">{{ $t('views.AdminModelBackendsView.preview_badge') }}</span>
                </td>
                <td class="table-cell-numeric">
                  <Button
                    v-if="pipelineCount(backend) > 0"
                    variant="secondary-text"
                    size="sm"
                    class="min-w-6 px-2 py-1 text-xs underline underline-offset-2"
                    :aria-label="$t('views.AdminModelBackendsView.view_pipelines_for', { name: backend.name })"
                    :data-testid="`admin-model-backends-pipelines-count-${backend.id}`"
                    @click="openRefsDialog(backend)"
                  >
                    {{ pipelineCount(backend) }}
                  </Button>
                  <span
                    v-else
                    class="text-muted-foreground"
                    :data-testid="`admin-model-backends-pipelines-count-${backend.id}`"
                  >0</span>
                </td>
                <td class="table-cell-numeric">
                  <MenuButton
                    :open="actionMenuForId === backend.id"
                    aria-haspopup="menu"
                    stop-propagation
                    panel-placement="anchored"
                    class="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
                    panel-class="z-50 w-44 rounded-lg border border-border bg-card py-1 shadow-lg"
                    :panel-label="$t('views.AdminModelBackendsView.actions_for', { name: backend.name })"
                    :aria-label="$t('views.AdminModelBackendsView.actions_for', { name: backend.name })"
                    data-testid="admin-model-backends-action-menu"
                    @update:open="onActionMenuOpen(backend, $event)"
                  >
                    <template #trigger>
                      <MoreVertical class="h-3.5 w-3.5" aria-hidden="true" />
                    </template>
                    <template #panel="{ close }">
                      <MenuItem class="flex w-full items-center px-3 py-2 text-left text-sm hover:bg-accent" data-testid="admin-model-backends-menu-edit" @click="runRowAction(close, () => openEditForm(backend))"> <!-- NOSONAR (Web:MouseEventWithoutKeyboardEquivalentCheck): MenuItem renders a native button role=menuitem and handles Enter/Space activation internally; @click listens to its emitted activation, not a raw mouse handler. -->
                        {{ $t('views.AdminModelBackendsView.edit_action') }}
                      </MenuItem>
                      <MenuItem class="flex w-full items-center px-3 py-2 text-left text-sm text-destructive hover:bg-accent" data-testid="admin-model-backends-menu-delete" @click="runRowAction(close, () => confirmDelete(backend))"> <!-- NOSONAR (Web:MouseEventWithoutKeyboardEquivalentCheck): MenuItem renders a native button role=menuitem and handles Enter/Space activation internally; @click listens to its emitted activation, not a raw mouse handler. -->
                        {{ $t('views.AdminModelBackendsView.delete_action') }}
                      </MenuItem>
                    </template>
                  </MenuButton>
                </td>
              </tr>
            </tbody>
            </table>
          </div>
        </details>

        <DataCard
          v-if="editBackendId"
          heading-level="h2"
          padding="lg"
          :title="$t('views.AdminModelBackendsView.edit_model_backend')"
        >
          <form @submit.prevent="updateBackend">
            <ModelBackendFormFields
              mode="edit"
              :form-data="formData"
              :provider-options="providerOptions"
              :show-base-url="showBaseUrl"
              name-testid="admin-model-backends-edit-name"
              display-name-testid="admin-model-backends-edit-display-name"
              model-id-testid="admin-model-backends-edit-model-id"
              base-url-testid="admin-model-backends-edit-base-url"
              allow-insecure-http-testid="admin-model-backends-edit-allow-insecure-http"
              api-key-testid="admin-model-backends-edit-api-key"
              api-key-reveal-testid="admin-model-backends-edit-api-key-reveal"
              default-params-testid="admin-model-backends-edit-params"
              visibility-testid="admin-model-backends-edit-visibility"
              @update="patchForm"
            />
            <div v-if="formError" class="mt-4 text-sm text-destructive">{{ formError }}</div>
            <div class="mt-4 flex items-center gap-2">
              <Button :disabled="!canSubmitEdit" type="submit" data-testid="admin-model-backends-save">
                {{ saving ? $t('views.AdminModelBackendsView.saving') : $t('views.AdminModelBackendsView.save') }}
              </Button>
              <Button
                variant="secondary"
                data-testid="admin-model-backends-edit-cancel"
                @click="closeEditForm"
              >
                {{ $t('views.AdminModelBackendsView.cancel') }}
              </Button>
            </div>
          </form>
        </DataCard>

        <div v-if="deleteConfirmBackendId" class="rounded-lg border border-destructive/50 bg-destructive/10 p-4">
          <p class="text-sm font-medium text-destructive-text">{{ $t('views.AdminModelBackendsView.delete_confirm', { name: deleteConfirmName }) }}</p>
          <p class="mt-1 text-sm text-destructive-text">{{ $t('views.AdminModelBackendsView.this_action_cannot_be_undone') }}</p>
          <div class="mt-3 flex items-center gap-2">
          <Button :disabled="deleting" variant="danger" data-testid="admin-model-backends-delete-confirm" @click="deleteBackend">
            {{ deleting ? $t('views.AdminModelBackendsView.deleting') : $t('views.AdminModelBackendsView.delete') }}
          </Button>
            <Button
              variant="secondary"
              data-testid="admin-model-backends-cancel"
              @click="closeForm"
            >
              {{ $t('views.AdminModelBackendsView.cancel') }}
            </Button>
          </div>
          <div v-if="deleteError" class="mt-2 text-sm text-destructive-text">{{ deleteError }}</div>
        </div>

        <ModalDialog
          v-model:visible="refsDialogOpen"
          :id="refsDialogId"
          :modal="true"
          :closable="false"
          :dismissable-mask="true"
          :style="{ width: '44rem', maxWidth: '95vw' }"
          data-testid="admin-model-backends-refs-dialog"
        >
          <template #header>
            <div :id="`${refsDialogId}_header`" class="text-lg font-semibold">
              {{ $t('views.AdminModelBackendsView.pipeline_references_for', { name: refsDialogName }) }}
            </div>
          </template>
          <div class="min-h-24">
            <LoadingSpinner v-if="refsState.loading" />
            <div v-else-if="refsState.error" class="flex items-center gap-2 text-sm text-destructive">
              <span>{{ refsState.error }}</span>
              <Button
                variant="secondary"
                size="sm"
                data-testid="admin-model-backends-refs-retry"
                @click="retryRefs"
              >
                {{ $t('views.AdminModelBackendsView.retry') }}
              </Button>
            </div>
            <div v-else-if="refsState.data">
              <div
                v-if="refsState.data.items.length === 0"
                class="text-sm text-muted-foreground"
                data-testid="admin-model-backends-refs-empty"
              >
                {{ $t('views.AdminModelBackendsView.no_pipeline_refs') }}
              </div>
              <template v-else>
                <div class="table-wrapper">
                  <table class="w-full text-left text-xs" data-testid="admin-model-backends-refs-table">
                    <thead>
                      <tr>
                        <th class="table-header">{{ $t('views.AdminModelBackendsView.pipeline_name') }}</th>
                        <th class="table-header">{{ $t('views.AdminModelBackendsView.agent_name') }}</th>
                        <th class="table-header">{{ $t('views.AdminModelBackendsView.reference_type') }}</th>
                      </tr>
                    </thead>
                    <tbody class="divide-y divide-border">
                      <tr v-for="ref in refsState.data.items" :key="`${ref.pipeline_id}-${ref.agent_id ?? 'direct'}`" class="hover:bg-muted/30">
                        <td class="table-cell font-medium">{{ ref.pipeline_name }}</td>
                        <td class="table-cell text-muted-foreground">{{ ref.agent_name || '\u2014' }}</td>
                        <td class="table-cell">
                          <span
                            class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
                            :class="ref.reference_type === 'direct_node' ? 'bg-primary/10 text-primary-text' : 'bg-warning/10 text-warning-text'"
                          >
                            {{ ref.reference_type === 'direct_node' ? $t('views.AdminModelBackendsView.ref_type_direct') : $t('views.AdminModelBackendsView.ref_type_agent') }}
                          </span>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div v-if="refsHasPagination()" class="mt-2 flex items-center gap-2 text-xs text-muted-foreground">
                  <span>{{ $t('views.AdminModelBackendsView.refs_page_info', { page: refsPage(), total: refsTotalPages() }) }}</span>
                  <Button
                    v-if="refsPage() > 1"
                    variant="secondary"
                    size="sm"
                    data-testid="admin-model-backends-refs-prev"
                    @click="pageRefs(refsPage() - 1)"
                  >
                    {{ $t('views.AdminModelBackendsView.previous') }}
                  </Button>
                  <Button
                    v-if="refsPage() < refsTotalPages()"
                    variant="secondary"
                    size="sm"
                    data-testid="admin-model-backends-refs-next"
                    @click="pageRefs(refsPage() + 1)"
                  >
                    {{ $t('views.AdminModelBackendsView.next') }}
                  </Button>
                </div>
              </template>
            </div>
          </div>
          <template #footer>
            <div class="flex justify-end">
              <Button
                variant="secondary"
                data-testid="admin-model-backends-refs-close"
                @click="refsDialogOpen = false"
              >
                {{ $t('common.close') }}
              </Button>
            </div>
          </template>
        </ModalDialog>
      </template>
    </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import { ref, reactive, computed, useId, watch } from 'vue'
import { api } from '../lib/api/client'
import { useDataFetch } from '../composables/useDataFetch'
import type { components } from '../lib/api/client'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import FeatureGate from '../components/FeatureGate.vue'
import DataCard from '../components/ui/DataCard.vue'
import ModelBackendFormFields from '../components/model-backends/ModelBackendFormFields.vue'
import { formatApiError } from '../lib/api/formatError'
import { useProductAnalytics } from '../composables/useProductAnalytics'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import { useModelBackendForm } from '../composables/useModelBackendForm'
import type { ModelBackendItem, ProviderOption } from '../composables/useModelBackendForm'
import Button from '../components/ui/Button.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import MenuButton from '../components/ui/MenuButton.vue'
import MenuItem from '../components/ui/MenuItem.vue'
import ModalDialog from '../components/shared/ModalDialog.vue'
import { MoreVertical } from '@lucide/vue'
import { useI18n } from 'vue-i18n'
type PipelineRefItem = components['schemas']['PipelineReference']

const { t } = useI18n()
const { track } = useProductAnalytics()

// The admin page's own provider vocabulary, unchanged by the shared-form
// extraction: the same 13 providers in the same order, each with the label key
// it has always used. The form is provider-agnostic and renders whatever list
// its owner hands it; the first-run wizard supplies the curated presets
// instead.
const ADMIN_PROVIDER_CHOICES: { value: string; labelKey: string }[] = [
  { value: 'anthropic', labelKey: 'views.AdminModelBackendsView.provider_anthropic' },
  { value: 'openai', labelKey: 'views.AdminModelBackendsView.provider_openai' },
  { value: 'opencode', labelKey: 'views.AdminModelBackendsView.provider_opencode' },
  { value: 'azure_openai', labelKey: 'views.AdminModelBackendsView.azure_openai' },
  { value: 'ollama', labelKey: 'views.AdminModelBackendsView.provider_ollama' },
  { value: 'groq', labelKey: 'views.AdminModelBackendsView.provider_groq' },
  { value: 'deepseek', labelKey: 'views.AdminModelBackendsView.provider_deepseek' },
  { value: 'gemini', labelKey: 'views.AdminModelBackendsView.provider_gemini' },
  { value: 'mistral', labelKey: 'views.AdminModelBackendsView.provider_mistral' },
  { value: 'cohere', labelKey: 'views.AdminModelBackendsView.provider_cohere' },
  { value: 'togetherai', labelKey: 'views.AdminModelBackendsView.provider_togetherai' },
  { value: 'fireworks', labelKey: 'views.AdminModelBackendsView.provider_fireworks' },
  { value: 'openrouter', labelKey: 'views.AdminModelBackendsView.provider_openrouter' },
]

const providerChoices = computed<ProviderOption[]>(() =>
  ADMIN_PROVIDER_CHOICES.map(({ value, labelKey }) => ({ value, label: t(labelKey) })),
)

const {
  formData,
  mode: formMode,
  editBackendId,
  saving,
  formError,
  showBaseUrl,
  providerOptions,
  presets,
  presetsError,
  loadPresets,
  selectedPresetId,
  selectedPreset,
  safePresetDocsUrl,
  manualMode,
  canSubmitCreate,
  canSubmitEdit,
  openAddForm: resetAddForm,
  openEditForm: resetEditForm,
  applyPreset,
  clearPreset,
  setManualMode,
  closeForm: resetForm,
  closeEditForm,
  patchForm,
  createBackend: postCreateBackend,
  updateBackend: patchUpdateBackend,
} = useModelBackendForm(providerChoices)

const { data: backendsResp, loading, error, load: loadBackends } = useDataFetch(
  () => api.GET('/api/v1/model-backends'),
  { initialValue: { items: [] } as { items: ModelBackendItem[] } }
)

const nativeBackends = computed(() => (backendsResp.value?.items ?? []).filter(b => (b.tier ?? 'native') !== 'preview' && (b.tier ?? 'native') !== 'in_dev'))
const previewBackends = computed(() => (backendsResp.value?.items ?? []).filter(b => b.tier === 'preview'))

// The API serialises visibility as an enum; render its translated label and
// fall back to the raw value (or an em dash when empty) so an unknown future
// scope never renders as a blank cell (STATE-6).
function visibilityLabel(visibility: string): string {
  if (visibility === 'org') return t('views.AdminModelBackendsView.visibility_org')
  if (visibility === 'private') return t('views.AdminModelBackendsView.visibility_private')
  return visibility || '\u2014'
}

const deleteConfirmBackendId = ref<string | null>(null)
const deleteConfirmName = ref('')
const deleting = ref(false)
const deleteError = ref<string | null>(null)

interface PipelineRefsResponse {
  items: PipelineRefItem[]
  total: number
  page: number
  page_size: number
}

interface RefsPanelState {
  loading: boolean
  error: string | null
  data: PipelineRefsResponse | null
}

const refsState = reactive<RefsPanelState>({ loading: false, error: null, data: null })
const refsDialogOpen = ref(false)
const refsDialogBackend = ref<ModelBackendItem | null>(null)
const refsDialogName = ref('')
const refsDialogId = useId()
const actionMenuForId = ref<string | null>(null)
let refsRequestGeneration = 0

function pipelineCount(backend: ModelBackendItem): number {
  return backend.pipeline_count ?? 0
}

function openRefsDialog(backend: ModelBackendItem): void {
  refsDialogBackend.value = backend
  refsDialogName.value = backend.name
  refsDialogOpen.value = true
  void fetchPipelineRefs(backend.id, 1)
}

function onActionMenuOpen(backend: ModelBackendItem, open: boolean): void {
  actionMenuForId.value = open ? backend.id : null
}

function runRowAction(close: (restoreFocus?: boolean) => void, action: () => void): void {
  close(true)
  actionMenuForId.value = null
  action()
}

async function fetchPipelineRefs(backendId: string, page: number) {
  const generation = ++refsRequestGeneration
  refsState.loading = true
  refsState.error = null
  let data: PipelineRefsResponse | undefined
  let err: unknown
  try {
    const result = await api.GET('/api/v1/model-backends/{backend_id}/pipeline-references', {
      params: { path: { backend_id: backendId }, query: { page, page_size: 20 } },
    })
    data = result.data as PipelineRefsResponse | undefined
    err = result.error
  } catch (e: unknown) {
    err = e
  }
  if (generation !== refsRequestGeneration) return
  if (err) {
    refsState.error = formatApiError(err)
  } else if (data) {
    refsState.data = data
  }
  refsState.loading = false
}

function retryRefs() {
  const backend = refsDialogBackend.value
  if (backend) void fetchPipelineRefs(backend.id, 1)
}

function pageRefs(page: number) {
  const backend = refsDialogBackend.value
  if (backend) void fetchPipelineRefs(backend.id, page)
}

function refsPage(): number {
  return refsState.data?.page ?? 1
}

function refsTotalPages(): number {
  const data = refsState.data
  return data && data.page_size > 0 ? Math.ceil(data.total / data.page_size) : 1
}

function refsHasPagination(): boolean {
  const data = refsState.data
  return !!data && data.total > data.page_size
}

function openAddForm() {
  deleteConfirmBackendId.value = null
  resetAddForm()
}

function openEditForm(backend: ModelBackendItem) {
  deleteConfirmBackendId.value = null
  resetEditForm(backend)
}

function closeForm() {
  deleteConfirmBackendId.value = null
  resetForm()
}

async function createBackend() {
  const created = await postCreateBackend()
  if (!created) return
  deleteConfirmBackendId.value = null
  track(ANALYTICS_EVENTS.MODEL_BACKEND_ADDED, { model_backend_id: created.id })
  void loadBackends()
}

async function updateBackend() {
  const updated = await patchUpdateBackend()
  if (updated) void loadBackends()
}

function confirmDelete(backend: ModelBackendItem) {
  deleteConfirmBackendId.value = backend.id
  deleteConfirmName.value = backend.display_name || backend.name
  editBackendId.value = null
  deleteError.value = null
}

async function deleteBackend() {
  if (!deleteConfirmBackendId.value) return
  deleting.value = true
  deleteError.value = null
  try {
    const { error: err, response } = await api.DELETE('/api/v1/model-backends/{backend_id}', {
      params: { path: { backend_id: deleteConfirmBackendId.value } },
    })
    if (err) {
      deleteError.value = formatApiError(err)
    } else if (response.status === 204 || response.ok) {
      deleteConfirmBackendId.value = null
      void loadBackends()
    }
  } catch (e: unknown) {
    deleteError.value = formatApiError(e)
  } finally {
    deleting.value = false
  }
}

watch(refsDialogOpen, (open) => {
  if (!open) {
    refsRequestGeneration += 1
    refsDialogBackend.value = null
    refsDialogName.value = ''
    refsState.loading = false
    refsState.error = null
    refsState.data = null
  }
})

/* onMounted handled by useDataFetch */
</script>
