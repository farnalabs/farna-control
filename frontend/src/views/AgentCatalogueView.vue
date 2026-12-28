<template>
  <div class="page-wide py-8" data-testid="agent-catalogue">
    <PageHeader
      :title="$t('views.AgentCatalogueView.title')"
      :subtitle="$t('views.AgentCatalogueView.subtitle')"
    />

    <p class="mt-4 max-w-3xl text-sm text-muted-foreground" data-testid="agent-catalogue-intro">
      {{ $t('views.AgentCatalogueView.intro') }}
    </p>

    <ErrorAlert
      v-if="copyError"
      :message="copyError"
      :on-retry="retryCopy"
      class="mt-4"
      data-testid="agent-catalogue-copy-error"
    />

    <section class="mt-6" aria-labelledby="agent-catalogue-bundles-heading">
      <h2 id="agent-catalogue-bundles-heading" class="text-lg font-medium">
        {{ $t('views.AgentCatalogueView.bundles_heading') }}
      </h2>

      <div
        v-if="loading"
        class="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3"
        data-testid="agent-catalogue-loading"
      >
        <output class="sr-only" aria-live="polite">{{ $t('views.AgentCatalogueView.loading') }}</output>
        <CardSkeleton v-for="n in 4" :key="`agent-catalogue-skeleton-${n}`" :lines="3" />
      </div>

      <ErrorAlert
        v-else-if="error"
        :message="error"
        :on-retry="loadCatalogue"
        class="mt-4"
        data-testid="agent-catalogue-error"
      />

      <EmptyState
        v-else-if="bundles.length === 0"
        class="mt-4"
        :title="$t('views.AgentCatalogueView.empty_title')"
        :description="$t('views.AgentCatalogueView.empty_description')"
        data-testid="agent-catalogue-empty"
      />

      <div
        v-else
        class="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3"
        data-testid="agent-catalogue-bundles"
      >
        <BaseCard
          v-for="bundle in bundles"
          :key="bundle.identifier"
          as="article"
          padding="lg"
          class="flex flex-col"
          :data-testid="`agent-catalogue-bundle-${bundle.identifier}`"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="badge badge-context-teal" data-testid="agent-catalogue-kind-badge">
              {{ kindLabel(bundle.kind) }}
            </span>
          </div>
          <h3 class="mt-2 text-base font-medium text-foreground">{{ bundle.name }}</h3>
          <p class="mt-2 flex-1 text-sm text-muted-foreground">{{ selectedDescription(bundle) }}</p>

          <dl class="mt-4 space-y-1 text-xs text-muted-foreground">
            <div class="flex gap-2">
              <dt class="font-medium">{{ $t('views.AgentCatalogueView.version_label') }}</dt>
              <dd data-testid="agent-catalogue-version">{{ selectedVersionFor(bundle) }}</dd>
            </div>
            <div class="flex flex-wrap gap-2">
              <dt class="font-medium">{{ $t('views.AgentCatalogueView.digest_label') }}</dt>
              <dd class="break-all font-mono" data-testid="agent-catalogue-digest">{{ selectedDigest(bundle) }}</dd>
            </div>
          </dl>

          <div v-if="versionOptions(bundle).length > 1" class="mt-3">
            <label
              :for="`agent-catalogue-version-${bundle.identifier}`"
              class="mb-1 block text-xs font-medium text-muted-foreground"
            >
              {{ $t('views.AgentCatalogueView.version_select_label') }}
            </label>
            <AppSelect
              :model-value="selectedVersionFor(bundle)"
              :input-id="`agent-catalogue-version-${bundle.identifier}`"
              :aria-label="$t('views.AgentCatalogueView.version_select_label')"
              :options="versionSelectOptions(bundle)"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="agent-catalogue-version-select"
              @update:model-value="onVersionChange(bundle, $event)"
            />
          </div>

          <p class="mt-3 text-xs text-muted-foreground" data-testid="agent-catalogue-compatibility">
            {{ compatibleText(compatibleStackNames(bundle)) }}
          </p>

          <Notice
            v-if="selectedDeprecated(bundle)"
            variant="warning"
            live="polite"
            :title="$t('views.AgentCatalogueView.deprecated')"
            :message="selectedDeprecationNotice(bundle) ?? ''"
            padding="sm"
            radius="md"
            class="mt-3 text-xs"
            data-testid="agent-catalogue-deprecation-notice"
          >
            <p v-if="selectedReplacedByVersion(bundle)">
              {{ $t('views.AgentCatalogueView.replaced_by', { version: selectedReplacedByVersion(bundle) }) }}
            </p>
          </Notice>

          <p
            v-if="selectedRequiredEnvironmentCapabilities(bundle).length > 0"
            class="mt-3 text-xs text-muted-foreground"
          >
            {{ needsText(selectedRequiredEnvironmentCapabilities(bundle)) }}
          </p>

          <div v-if="canCurate" class="mt-4 flex flex-wrap gap-2">
            <Button
              type="button"
              :loading="copyingIdentifier === bundle.identifier"
              class="px-3 py-1.5 text-sm"
              data-testid="agent-catalogue-copy-button"
              @click="copyBundle(bundle)"
            >
              {{ copyingIdentifier === bundle.identifier ? $t('views.AgentCatalogueView.copying') : $t('views.AgentCatalogueView.copy_to_edit') }}
            </Button>
            <Button
              type="button"
              variant="secondary"
              class="px-3 py-1.5 text-sm"
              data-testid="agent-catalogue-add-button"
              @click="openAddDialog(bundle)"
            >
              {{ $t('views.AgentCatalogueView.add_to_pipeline') }}
            </Button>
          </div>
        </BaseCard>
      </div>
    </section>

    <section class="mt-8" aria-labelledby="agent-catalogue-copies-heading" data-testid="agent-catalogue-copies">
      <h2 id="agent-catalogue-copies-heading" class="text-lg font-medium">
        {{ $t('views.AgentCatalogueView.copies_heading') }}
      </h2>

      <div v-if="copiesLoading" class="mt-4" data-testid="agent-catalogue-copies-loading">
        <LoadingSpinner />
        <output class="sr-only">{{ $t('views.AgentCatalogueView.loading') }}</output>
      </div>

      <ErrorAlert
        v-else-if="copiesError"
        :message="copiesError"
        :on-retry="loadCopies"
        class="mt-4"
        data-testid="agent-catalogue-copies-error"
      />

      <EmptyState
        v-else-if="copies.length === 0"
        class="mt-4"
        :title="$t('views.AgentCatalogueView.copies_empty_title')"
        :description="$t('views.AgentCatalogueView.copies_empty_description')"
        data-testid="agent-catalogue-copies-empty"
      />

      <div v-else class="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
        <BaseCard
          v-for="copy in copies"
          :key="copy.id"
          as="article"
          padding="lg"
          class="flex flex-col"
          :data-testid="`agent-catalogue-copy-${copy.id}`"
        >
          <h3 class="text-base font-medium text-foreground">{{ copy.name }}</h3>
          <p
            v-if="copy.catalogue_source"
            class="mt-2 text-xs text-muted-foreground"
            data-testid="agent-catalogue-copy-provenance"
          >
            {{ basedOnText(copy.catalogue_source.identifier, copy.catalogue_source.version, copy.catalogue_source.digest) }}
          </p>
          <Badge
            class="mt-3 w-fit"
            :variant="copy.diverged_from_source ? 'warning' : 'success'"
            data-testid="agent-catalogue-copy-status"
          >
            {{ copy.diverged_from_source ? $t('views.AgentCatalogueView.diverged_from_source') : $t('views.AgentCatalogueView.matches_source') }}
          </Badge>
          <div class="mt-4">
            <Button
              as="router-link"
              :to="`/agents/${copy.id}/edit`"
              variant="secondary"
              class="px-3 py-1.5 text-sm"
              data-testid="agent-catalogue-edit-copy"
            >
              {{ $t('views.AgentCatalogueView.edit_copy') }}
            </Button>
          </div>
        </BaseCard>
      </div>
    </section>

    <FormDialog
      v-model:open="addDialogOpen"
      :title="addDialogTitle"
      :description="$t('views.AgentCatalogueView.add_dialog_description')"
      :confirm-text="$t('views.AgentCatalogueView.add_confirm')"
      :loading="adding"
      :confirm-disabled="!selectedPipelineId || !selectedBundle"
      cancel-test-id="agent-catalogue-add-cancel"
      confirm-test-id="agent-catalogue-add-confirm"
      @confirm="confirmAddToPipeline"
    >
      <div class="space-y-3" data-testid="agent-catalogue-add-dialog">
        <ErrorAlert
          v-if="addError"
          :message="addError"
          :on-retry="confirmAddToPipeline"
          data-testid="agent-catalogue-add-error"
        />
        <div v-if="pipelinesLoading" data-testid="agent-catalogue-add-pipelines-loading">
          <LoadingSpinner />
          <output class="sr-only">{{ $t('views.AgentCatalogueView.loading') }}</output>
        </div>
        <ErrorAlert
          v-else-if="pipelinesError"
          :message="pipelinesError"
          :on-retry="loadPipelines"
          data-testid="agent-catalogue-add-pipelines-error"
        />
        <p
          v-else-if="pipelineOptions.length === 0"
          class="text-sm text-muted-foreground"
          data-testid="agent-catalogue-add-pipelines-empty"
        >
          {{ $t('views.AgentCatalogueView.no_pipelines') }}
        </p>
        <RadioGroup
          v-else
          v-model="selectedPipelineId"
          :options="pipelineOptions"
          :aria-label="$t('views.AgentCatalogueView.pipeline_label')"
          option-class="flex items-center gap-2 rounded-md border border-border p-2 text-sm hover:bg-accent cursor-pointer"
          control-class="accent-primary"
          data-testid="agent-catalogue-pipeline-picker"
        />
      </div>
    </FormDialog>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useCurrentUser } from '../composables/useCurrentUser'
import { useAgentCatalogue } from '../composables/useAgentCatalogue'
import type { AgentCatalogueBundle } from '../composables/useAgentCatalogue'
import PageHeader from '../components/shared/PageHeader.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import Notice from '../components/shared/Notice.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import RadioGroup from '../components/ui/RadioGroup.vue'

const { isOperator } = useCurrentUser()
const canCurate = computed(() => isOperator.value)

const {
  loading,
  error,
  loadCatalogue,
  bundles,
  versionOptions,
  selectedVersionFor,
  selectVersion,
  selectedDigest,
  selectedDescription,
  selectedRequiredEnvironmentCapabilities,
  compatibleStackNames,
  compatibleText,
  selectedDeprecated,
  selectedDeprecationNotice,
  selectedReplacedByVersion,
  versionSelectOptions,
  copyingIdentifier,
  copyError,
  copies,
  copiesLoading,
  copiesError,
  loadCopies,
  copyBundle,
  retryCopy,
  addDialogOpen,
  selectedBundle,
  selectedPipelineId,
  adding,
  addError,
  pipelinesLoading,
  pipelinesError,
  pipelineOptions,
  addDialogTitle,
  kindLabel,
  needsText,
  basedOnText,
  loadPipelines,
  openAddDialog,
  confirmAddToPipeline,
} = useAgentCatalogue()

function onVersionChange(bundle: AgentCatalogueBundle, value: unknown): void {
  if (typeof value === 'string') selectVersion(bundle, value)
}
</script>
