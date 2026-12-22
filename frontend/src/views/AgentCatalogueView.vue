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
      :retryable="false"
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
          <p class="mt-2 flex-1 text-sm text-muted-foreground">{{ bundle.description }}</p>

          <dl class="mt-4 space-y-1 text-xs text-muted-foreground">
            <div class="flex gap-2">
              <dt class="font-medium">{{ $t('views.AgentCatalogueView.version_label') }}</dt>
              <dd data-testid="agent-catalogue-version">{{ bundle.version }}</dd>
            </div>
            <div class="flex flex-wrap gap-2">
              <dt class="font-medium">{{ $t('views.AgentCatalogueView.digest_label') }}</dt>
              <dd class="break-all font-mono" data-testid="agent-catalogue-digest">{{ bundle.digest }}</dd>
            </div>
          </dl>

          <p
            v-if="bundle.required_environment_capabilities.length > 0"
            class="mt-3 text-xs text-muted-foreground"
          >
            {{ needsText(bundle.required_environment_capabilities) }}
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
          :retryable="false"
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
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { useDataFetch } from '../composables/useDataFetch'
import { useCurrentUser } from '../composables/useCurrentUser'
import PageHeader from '../components/shared/PageHeader.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import RadioGroup from '../components/ui/RadioGroup.vue'
import type { RadioOption } from '../components/ui/RadioGroup.vue'

type AgentCatalogueBundle = components['schemas']['AgentCatalogueBundleResponse']
type AgentCatalogueListResponse = components['schemas']['AgentCatalogueListResponse']
type AgentResponse = components['schemas']['AgentResponse']
type PipelineListResponse = components['schemas']['PipelineListResponse']

const router = useRouter()
const { t } = useI18n()
const { isOperator } = useCurrentUser()

const canCurate = computed(() => isOperator.value)

const {
  loading,
  error,
  data: catalogueData,
  load: loadCatalogue,
} = useDataFetch<AgentCatalogueListResponse>(
  async () => {
    const { data, error: err } = await api.GET('/api/v1/agents/catalogue')
    if (err) return { data: undefined, error: err }
    return { data: data as AgentCatalogueListResponse, error: undefined }
  },
  { initialValue: { items: [] as AgentCatalogueBundle[], total: 0 } },
)

const bundles = computed<AgentCatalogueBundle[]>(() => catalogueData.value.items)

const copyingIdentifier = ref<string | null>(null)
const copyError = ref<string | null>(null)

const copies = ref<AgentResponse[]>([])
const copiesLoading = ref(true)
const copiesError = ref<string | null>(null)

const addDialogOpen = ref(false)
const selectedBundle = ref<AgentCatalogueBundle | null>(null)
const selectedPipelineId = ref<string | null>(null)
const adding = ref(false)
const addError = ref<string | null>(null)
const pipelines = ref<Array<{ id: string; name: string; archived_at?: string | null }>>([])
const pipelinesLoading = ref(false)
const pipelinesError = ref<string | null>(null)

const pipelineOptions = computed<RadioOption[]>(() =>
  pipelines.value.map((pipeline) => ({
    value: pipeline.id,
    label: pipeline.name,
    testid: `agent-catalogue-pipeline-option-${pipeline.id}`,
  })),
)

const addDialogTitle = computed(() =>
  selectedBundle.value
    ? t('views.AgentCatalogueView.add_dialog_title', { name: selectedBundle.value.name })
    : t('views.AgentCatalogueView.add_to_pipeline'),
)

function kindLabel(kind: string): string {
  return kind === 'runtime'
    ? t('views.AgentCatalogueView.kind_runtime')
    : t('views.AgentCatalogueView.kind_persona')
}

function needsText(capabilities: string[]): string {
  return t('views.AgentCatalogueView.needs', { capabilities: capabilities.join(', ') })
}

function basedOnText(identifier: string, version: string, digest: string): string {
  return t('views.AgentCatalogueView.based_on', { identifier, version, digest })
}

async function loadCopies(): Promise<void> {
  copiesLoading.value = true
  copiesError.value = null
  try {
    const found: AgentResponse[] = []
    let page = 1
    let fetched = 0
    let total = 0
    do {
      const { data, error: err } = await api.GET('/api/v1/agents', {
        params: { query: { page, page_size: 100 } },
      })
      if (err) {
        copiesError.value = formatApiError(err)
        return
      }
      const items = data?.items ?? []
      total = data?.total ?? 0
      fetched += items.length
      found.push(...items.filter((agent): agent is AgentResponse => Boolean(agent.catalogue_source)))
      page += 1
      if (items.length === 0) break
    } while (fetched < total)
    copies.value = found
  } catch (e) {
    copiesError.value = formatApiError(e)
  } finally {
    copiesLoading.value = false
  }
}

async function copyBundle(bundle: AgentCatalogueBundle): Promise<void> {
  copyError.value = null
  copyingIdentifier.value = bundle.identifier
  try {
    const { data, error: err } = await api.POST('/api/v1/agents/catalogue/{identifier}/copy', {
      params: { path: { identifier: bundle.identifier } },
    })
    if (err || !data) {
      copyError.value = err ? formatApiError(err) : t('views.AgentCatalogueView.copy_failed')
      return
    }
    await router.push({ name: 'agent-edit', params: { id: data.id } })
  } catch (e) {
    copyError.value = formatApiError(e)
  } finally {
    copyingIdentifier.value = null
  }
}

async function loadPipelines(): Promise<void> {
  pipelinesLoading.value = true
  pipelinesError.value = null
  try {
    const { data, error: err } = await api.GET('/api/v1/pipelines', {
      params: { query: { page: 1, page_size: 100, include_archived: false } },
    })
    if (err) {
      pipelinesError.value = formatApiError(err)
      return
    }
    const list = (data as PipelineListResponse | undefined)?.items ?? []
    pipelines.value = list
      .filter((pipeline) => !pipeline.archived_at)
      .map((pipeline) => ({ id: pipeline.id, name: pipeline.name, archived_at: pipeline.archived_at ?? null }))
  } catch (e) {
    pipelinesError.value = formatApiError(e)
  } finally {
    pipelinesLoading.value = false
  }
}

function openAddDialog(bundle: AgentCatalogueBundle): void {
  selectedBundle.value = bundle
  selectedPipelineId.value = null
  addError.value = null
  addDialogOpen.value = true
  void loadPipelines()
}

async function confirmAddToPipeline(): Promise<void> {
  if (!selectedBundle.value || !selectedPipelineId.value) return
  addError.value = null
  adding.value = true
  try {
    const { data, error: err } = await api.POST(
      '/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}',
      {
        params: {
          path: {
            pipeline_id: selectedPipelineId.value,
            identifier: selectedBundle.value.identifier,
          },
        },
      },
    )
    if (err || !data) {
      addError.value = err ? formatApiError(err) : t('views.AgentCatalogueView.add_failed')
      return
    }
    addDialogOpen.value = false
    await router.push({ name: 'pipeline-editor', params: { id: data.pipeline_id } })
  } catch (e) {
    addError.value = formatApiError(e)
  } finally {
    adding.value = false
  }
}

onMounted(() => {
  void loadCopies()
})
</script>
