import { computed, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { exampleFormFields, type AgentEditorFormState, type SelectOption } from '../lib/agentEditorForm'
import {
  clearPreservedSettings,
  setPreservedSettings,
  type PreservedSettings,
} from '../lib/agentEditorPayloads'

type AgentResponse = components['schemas']['AgentResponse']
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type LibraryPrimitive = components['schemas']['LibraryPrimitiveResponse']

export interface AgentEditorSourcesContext {
  isEdit: ComputedRef<boolean>
  form: AgentEditorFormState
  originalSchemas: { input_schema_id: string | null; output_schema_id: string | null }
  preservedSettings: PreservedSettings
  parentVersionId: Ref<string>
  basedOnParentNo: Ref<number | null>
  parentAgentId: Ref<string | null>
  parentAgentName: Ref<string>
  startFromLibraryId: Ref<string | null>
  startMode: Ref<'blank' | 'existing' | 'seeded'>
  applyVersionConfig: (version: AgentVersionResponse) => void
  clearSourceSelection: () => void
  resetForm: () => void
  resetResourceState: () => void
  onHarnessSourceVersion: (agentId: string, versionId: string) => void
}

export function useAgentEditorSources(ctx: AgentEditorSourcesContext) {
  const { t } = useI18n()

  const sourceAgents = ref<AgentResponse[]>([])
  const sourceVersions = ref<AgentVersionResponse[]>([])
  const sourceExamples = ref<LibraryPrimitive[]>([])
  const selectedAgentId = ref('')
  const selectedAgentVersionId = ref('')
  const selectedExampleId = ref('')
  const sourceLoading = ref(false)
  const sourceError = ref<string | null>(null)
  const sourceAgentsLoaded = ref(false)
  const sourceExamplesLoaded = ref(false)
  let sourceVersionsRequestToken = 0

  const selectedAgent = computed(
    () => sourceAgents.value.find((agent) => agent.id === selectedAgentId.value) ?? null,
  )
  const publishedSourceVersions = computed(() =>
    sourceVersions.value.filter((version) => version.status === 'published'),
  )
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

  function applySourceVersion(): void {
    const agent = selectedAgent.value
    const version = publishedSourceVersions.value.find((item) => item.id === selectedAgentVersionId.value)
    if (!agent || !version) {
      ctx.clearSourceSelection()
      return
    }
    setPreservedSettings(agent, ctx.preservedSettings)
    ctx.form.name = t('views.AgentEditorView.copy_name', { name: agent.name })
    ctx.form.description = agent.description ?? ''
    ctx.form.slug = ''
    ctx.form.kind = version.kind
    ctx.applyVersionConfig(version)
    if (version.prompt_template == null) ctx.form.prompt_template = agent.prompt_template
    if (!version.model_backend_id && agent.model_backend_id) ctx.form.model_backend_id = agent.model_backend_id
    if (!version.input_schema_id && agent.input_schema_id) ctx.form.input_schema_id = agent.input_schema_id
    if (!version.output_schema_id && agent.output_schema_id) ctx.form.output_schema_id = agent.output_schema_id
    const pinsParent = version.kind === 'harness'
    ctx.parentVersionId.value = pinsParent ? version.id : ''
    ctx.basedOnParentNo.value = pinsParent ? version.version_no : null
    ctx.parentAgentId.value = pinsParent ? agent.id : null
    ctx.parentAgentName.value = pinsParent ? agent.name : ''
    ctx.startFromLibraryId.value = null
    if (pinsParent && selectedAgentId.value) {
      ctx.onHarnessSourceVersion(agent.id, version.id)
    }
  }

  function applySourceExample(): void {
    const example = sourceExamples.value.find((item) => item.id === selectedExampleId.value)
    if (!example) {
      ctx.clearSourceSelection()
      return
    }
    clearPreservedSettings(ctx.preservedSettings)
    Object.assign(ctx.form, exampleFormFields(example))
    ctx.originalSchemas.input_schema_id = null
    ctx.originalSchemas.output_schema_id = null
    ctx.parentVersionId.value = ''
    ctx.basedOnParentNo.value = null
    ctx.parentAgentId.value = null
    ctx.parentAgentName.value = ''
    ctx.startFromLibraryId.value = example.id
    ctx.resetResourceState()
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
    const token = ++sourceVersionsRequestToken
    sourceLoading.value = true
    sourceError.value = null
    sourceVersions.value = []
    try {
      const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
        params: { path: { agent_id: id }, query: { limit: 100 } },
      })
      if (token !== sourceVersionsRequestToken) return
      if (response.error) throw new Error(formatApiError(response.error))
      sourceVersions.value = response.data?.items ?? []
    } catch (err) {
      if (token !== sourceVersionsRequestToken) return
      sourceError.value = formatApiError(err)
    } finally {
      if (token === sourceVersionsRequestToken) sourceLoading.value = false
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

  function resetSourceState(): void {
    selectedAgentId.value = ''
    selectedAgentVersionId.value = ''
    selectedExampleId.value = ''
    sourceVersions.value = []
    sourceVersionsRequestToken += 1
    sourceExamples.value = []
    sourceAgents.value = []
    sourceLoading.value = false
    sourceError.value = null
    ctx.startFromLibraryId.value = null
    sourceAgentsLoaded.value = false
    sourceExamplesLoaded.value = false
  }

  watch(ctx.startMode, (mode) => {
    selectedAgentId.value = ''
    selectedAgentVersionId.value = ''
    selectedExampleId.value = ''
    sourceVersionsRequestToken += 1
    sourceVersions.value = []
    sourceError.value = null
    ctx.startFromLibraryId.value = null
    ctx.parentVersionId.value = ''
    ctx.basedOnParentNo.value = null
    ctx.resetForm()
    if (mode === 'existing') void loadSourceAgents()
    if (mode === 'seeded') void loadSourceExamples()
  })
  watch(selectedAgentId, (id) => {
    selectedAgentVersionId.value = ''
    ctx.parentVersionId.value = ''
    ctx.basedOnParentNo.value = null
    if (id) {
      void loadSourceVersions(id)
      return
    }
    sourceVersionsRequestToken += 1
    sourceVersions.value = []
    sourceError.value = null
    sourceLoading.value = false
  })
  watch(selectedAgentVersionId, () => applySourceVersion())
  watch(selectedExampleId, () => applySourceExample())

  return {
    sourceAgents,
    sourceVersions,
    sourceExamples,
    selectedAgentId,
    selectedAgentVersionId,
    selectedExampleId,
    sourceLoading,
    sourceError,
    sourceAgentsLoaded,
    sourceExamplesLoaded,
    selectedAgent,
    publishedSourceVersions,
    sourceAgentOptions,
    sourceVersionOptions,
    sourceExampleOptions,
    loadSourceAgents,
    loadSourceVersions,
    loadSourceExamples,
    resetSourceState,
  }
}
