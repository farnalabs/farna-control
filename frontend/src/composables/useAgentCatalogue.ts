import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { useDataFetch } from './useDataFetch'
import type { RadioOption } from '../components/ui/RadioGroup.vue'

export type AgentCatalogueBundle = components['schemas']['AgentCatalogueBundleResponse']
type AgentCatalogueListResponse = components['schemas']['AgentCatalogueListResponse']
type AgentResponse = components['schemas']['AgentResponse']
type PipelineListResponse = components['schemas']['PipelineListResponse']

export function useAgentCatalogue() {
  const router = useRouter()
  const { t } = useI18n()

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
    { initialValue: { items: [] as AgentCatalogueBundle[], total: 0 }, immediate: false },
  )

  const bundles = computed<AgentCatalogueBundle[]>(() => catalogueData.value.items)

  const copyingIdentifier = ref<string | null>(null)
  const copyError = ref<string | null>(null)
  const lastFailedCopyBundle = ref<AgentCatalogueBundle | null>(null)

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
          params: { query: { page, page_size: 100, catalogue_only: true } },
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
    lastFailedCopyBundle.value = null
    copyingIdentifier.value = bundle.identifier
    try {
      const { data, error: err } = await api.POST('/api/v1/agents/catalogue/{identifier}/copy', {
        params: { path: { identifier: bundle.identifier } },
      })
      if (err || !data) {
        lastFailedCopyBundle.value = bundle
        copyError.value = err ? formatApiError(err) : t('views.AgentCatalogueView.copy_failed')
        return
      }
      await router.push({ name: 'agent-edit', params: { id: data.id } })
    } catch (e) {
      lastFailedCopyBundle.value = bundle
      copyError.value = formatApiError(e)
    } finally {
      copyingIdentifier.value = null
    }
  }

  async function retryCopy(): Promise<void> {
    if (lastFailedCopyBundle.value) await copyBundle(lastFailedCopyBundle.value)
  }

  async function loadPipelines(): Promise<void> {
    pipelinesLoading.value = true
    pipelinesError.value = null
    try {
      const found: Array<{ id: string; name: string; archived_at?: string | null }> = []
      let page = 1
      let fetched = 0
      let total = 0
      do {
        const { data, error: err } = await api.GET('/api/v1/pipelines', {
          params: { query: { page, page_size: 100, include_archived: false } },
        })
        if (err) {
          pipelinesError.value = formatApiError(err)
          return
        }
        const response = data as PipelineListResponse | undefined
        const items = response?.items ?? []
        total = response?.total ?? 0
        fetched += items.length
        found.push(
          ...items.map((pipeline) => ({
            id: pipeline.id,
            name: pipeline.name,
            archived_at: pipeline.archived_at ?? null,
          })),
        )
        page += 1
        if (items.length === 0) break
      } while (fetched < total)
      pipelines.value = found.filter((pipeline) => !pipeline.archived_at)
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
    void loadCatalogue()
    void loadCopies()
  })

  return {
    loading,
    error,
    loadCatalogue,
    bundles,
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
  }
}
