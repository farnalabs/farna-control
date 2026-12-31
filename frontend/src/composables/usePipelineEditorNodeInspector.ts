import { computed, reactive, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { shortId } from '../utils/format'
import { doesNodeHaveCapabilityScope } from '../utils/pipeline-graph'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import {
  agentConnectorTypes,
  appendCapabilityEntry,
  buildCapabilityScope,
  connectorName as connectorNameFor,
  connectorNodeFieldTexts,
  ensureConnectorNodeBinding as ensureNodeBinding,
  nodeAgent,
  parseConnectorNodeJson,
  removeCapabilityEntry as removeScopeEntry,
  unboundAgentNodeLabels as collectUnboundAgentNodeLabels,
} from '../views/pipelineEditorNodeInspector'
import {
  isPlainRecord,
  type AgentRecord,
  type ConnectorRecord,
  type EditableConnectorBinding,
  type EditorNode,
  type ModelBackendRecord,
  type ParameterDefinition,
  type ParameterSchemaRecord,
  type ParameterSetRecord,
  type SchemaRecord,
} from '../views/pipelineEditorTypes'
import { narrowValueMap, setValue, type ParameterValueMap } from '../views/parameterValues'

export interface UsePipelineEditorNodeInspectorOptions {
  rawNodes: Ref<EditorNode[]>
  flowNodes: Ref<CanvasNodeProjection[]>
  selectedNodeData: Ref<EditorNode | null>
  agents: Ref<AgentRecord[]>
  connectors: Ref<ConnectorRecord[]>
  modelBackends: Ref<ModelBackendRecord[]>
  schemas: Ref<SchemaRecord[]>
  graphReadOnly: ComputedRef<boolean>
  canCreateParamSet: ComputedRef<boolean>
  runError: Ref<string | null>
  runErrorNeedsModelBackend: Ref<boolean>
}

export function usePipelineEditorNodeInspector({
  rawNodes,
  flowNodes,
  selectedNodeData,
  agents,
  connectors,
  modelBackends,
  schemas,
  graphReadOnly,
  canCreateParamSet,
  runError,
  runErrorNeedsModelBackend,
}: UsePipelineEditorNodeInspectorOptions) {
  const { t } = useI18n()

  function connectorName(binding: { type: string; instance_id: string } | null | undefined): string {
    return connectorNameFor(binding, connectors.value, shortId)
  }

  const connectorNodeFiltersText = ref('')
  const connectorNodeDataText = ref('')
  const connectorNodeJsonError = ref<string | null>(null)

  function loadConnectorNodeFields(node: { connector_binding?: EditableConnectorBinding | null } | null): void {
    connectorNodeJsonError.value = null
    const texts = connectorNodeFieldTexts(node)
    connectorNodeFiltersText.value = texts.filters
    connectorNodeDataText.value = texts.data
  }

  function ensureConnectorNodeBinding(): EditableConnectorBinding | null {
    return ensureNodeBinding(selectedNodeData.value)
  }

  const connectorNodeInstanceOptions = computed(() => [
    { value: '', label: t('views.PipelineEditorView.connector_node_select_connector') },
    ...connectors.value.map((c) => ({
      value: c.id,
      label: `${c.name} (${c.connector_type_id})`,
    })),
  ])

  const connectorNodeOperationOptions = computed(() => [
    { value: 'query', label: t('views.PipelineEditorView.connector_node_operation_query') },
    { value: 'write', label: t('views.PipelineEditorView.connector_node_operation_write') },
  ])

  function onConnectorNodeInstanceChange(value: unknown): void {
    if (graphReadOnly.value) return
    const id = String(value)
    const binding = ensureConnectorNodeBinding()
    if (!binding) return
    const connector = connectors.value.find((c) => c.id === id)
    binding.instance_id = id
    binding.type = connector?.connector_type_id ?? ''
    connectorNodeJsonError.value = null
  }

  function onConnectorNodeOperationChange(selected: unknown): void {
    if (graphReadOnly.value) return
    const binding = ensureConnectorNodeBinding()
    if (!binding) return
    binding.operation = selected === 'write' ? 'write' : 'query'
  }

  function onConnectorNodeResourceInput(event: Event): void {
    if (graphReadOnly.value) return
    const value = (event.target as HTMLInputElement).value
    const binding = ensureConnectorNodeBinding()
    if (!binding) return
    if (value.trim()) binding.resource = value
    else delete binding.resource
  }

  function onConnectorNodeJsonInput(field: 'filters' | 'data', event: Event): void {
    if (graphReadOnly.value) return
    const text = (event.target as HTMLTextAreaElement).value
    if (field === 'filters') connectorNodeFiltersText.value = text
    else connectorNodeDataText.value = text
    const parsed = parseConnectorNodeJson(text, isPlainRecord)
    if (!parsed.ok) {
      connectorNodeJsonError.value = parsed.reason === 'invalid'
        ? t('views.PipelineEditorView.connector_node_json_invalid', { field })
        : t('views.PipelineEditorView.connector_node_json_must_be_object', { field })
      return
    }
    connectorNodeJsonError.value = null
    const binding = ensureConnectorNodeBinding()
    if (!binding) return
    binding[field] = parsed.value
  }

  const nodeCapabilityScope = reactive<{ allowed_connectors: string[]; allowed_tools: string[]; context_scope: string[] }>({
    allowed_connectors: [],
    allowed_tools: [],
    context_scope: [],
  })
  const capabilityToolInput = ref('')
  const capabilityContextInput = ref('')

  const availableConnectorsForNode = computed(() => {
    const agent = nodeAgent(selectedNodeData.value, agents.value)
    const types = agentConnectorTypes(agent)
    if (types.size === 0) return []
    return connectors.value.filter((c) => types.has(c.connector_type_id))
  })

  const outOfScopeConnectors = computed(() => {
    const available = new Set(availableConnectorsForNode.value.map((c) => c.id))
    return nodeCapabilityScope.allowed_connectors.filter((v) => !available.has(v))
  })

  function syncCapabilityScopeToNode() {
    if (graphReadOnly.value) return
    if (!selectedNodeData.value) return
    const cs = nodeCapabilityScope
    const capability_scope = buildCapabilityScope(cs.allowed_connectors, cs.allowed_tools, cs.context_scope)
    selectedNodeData.value.capability_scope = capability_scope
    const fn = flowNodes.value.find((n) => n.id === selectedNodeData.value?.id)
    if (fn) {
      fn.data = { ...fn.data, hasCapabilityScope: capability_scope !== null }
    }
  }

  watch(nodeCapabilityScope, () => syncCapabilityScopeToNode(), { deep: true })

  function addCapabilityEntry(field: 'allowed_tools' | 'context_scope') {
    const input = field === 'allowed_tools' ? capabilityToolInput.value : capabilityContextInput.value
    if (!appendCapabilityEntry(nodeCapabilityScope[field], input)) return
    if (field === 'allowed_tools') capabilityToolInput.value = ''
    else capabilityContextInput.value = ''
  }

  function removeCapabilityEntry(field: 'allowed_tools' | 'context_scope', value: string) {
    removeScopeEntry(nodeCapabilityScope[field], value)
  }

  function resetCapabilityScope() {
    nodeCapabilityScope.allowed_connectors = []
    nodeCapabilityScope.allowed_tools = []
    nodeCapabilityScope.context_scope = []
  }

  function syncNodeToFlow() {
    const selected = selectedNodeData.value
    if (graphReadOnly.value || !selected) return
    const fn = flowNodes.value.find((n) => n.id === selected.id)
    if (fn) {
      fn.data = { ...fn.data, label: selected.label ?? '', description: selected.description || '', hasCapabilityScope: doesNodeHaveCapabilityScope(selected) }
    }
  }

  function bindAgentToSelectedNode(agentId: unknown): void {
    if (graphReadOnly.value) return
    if (typeof agentId !== 'string' || !agentId) return
    const node = selectedNodeData.value
    if (node?.node_type !== 'agent') return
    node.agent_id = agentId
    syncNodeToFlow()
    if (runError.value) {
      runError.value = null
      runErrorNeedsModelBackend.value = false
    }
  }

  function unboundAgentNodeLabels(): string[] {
    return collectUnboundAgentNodeLabels(rawNodes.value)
  }

  const paramSchemas = ref<ParameterSchemaRecord[]>([])
  const paramSets = ref<ParameterSetRecord[]>([])
  const selectedNodeParamSetId = ref<string | undefined>(undefined)
  const selectedNodeOverrides = ref<ParameterValueMap>({})

  function agentParamSchema(agentId: string | null | undefined): ParameterSchemaRecord | undefined {
    const agent = agents.value.find((a) => a.id === agentId)
    if (!agent?.parameter_schema_id) return undefined
    return paramSchemas.value.find((ps) => ps.id === agent.parameter_schema_id)
  }

  function agentParamSchemaName(agentId: string): string | undefined {
    return agentParamSchema(agentId)?.name
  }

  const availableParamSets = computed(() => {
    const schema = agentParamSchema(selectedNodeData.value?.agent_id)
    if (!schema) return []
    return paramSets.value.filter((ps) => ps.parameter_schema_id === schema.id)
  })

  const paramSetOverridesKeys = computed(() => Object.keys(selectedNodeOverrides.value))

  function paramDefByKey(key: string): ParameterDefinition | undefined {
    const schema = agentParamSchema(selectedNodeData.value?.agent_id)
    return (schema?.parameters ?? []).find((p) => p.name === key) as ParameterDefinition | undefined
  }

  function paramDefLabel(key: string): string {
    const def = paramDefByKey(key)
    return def?.label || def?.name || key
  }

  const paramSetOptions = computed(() => [
    { value: null, label: t('views.PipelineEditorView.no_set') },
    ...availableParamSets.value.map((ps) => ({ value: ps.id, label: ps.name })),
  ])

  const BOOLEAN_OVERRIDE_OPTIONS = [
    { value: null, label: '' },
    { value: true, label: 'true' },
    { value: false, label: 'false' },
  ]

  function selectOverrideOptions(key: string) {
    const options = paramDefByKey(key)?.options || []
    return [{ value: null, label: '' }, ...options.map((opt) => ({ value: opt, label: opt }))]
  }

  const modelBackendOverrideOptions = computed(() => [
    { value: null, label: '' },
    ...modelBackends.value.map((mb) => ({
      value: mb.id,
      label: mb.display_name || mb.name || shortId(mb.id),
    })),
  ])

  const schemaOverrideOptions = computed(() => [
    { value: null, label: '' },
    ...schemas.value.map((sch) => ({ value: sch.id, label: sch.name || shortId(sch.id) })),
  ])

  function setOverride(key: string, value: unknown) {
    setValue(selectedNodeOverrides.value, key, value === null ? undefined : value)
  }

  function onParamSetChange(value?: unknown) {
    if (value !== undefined) {
      selectedNodeParamSetId.value = (value ?? undefined) as string | undefined
    }
    if (!selectedNodeParamSetId.value) {
      selectedNodeOverrides.value = {}
      return
    }
    const set = paramSets.value.find((ps) => ps.id === selectedNodeParamSetId.value)
    selectedNodeOverrides.value = narrowValueMap(set?.values)
    if (selectedNodeData.value) {
      selectedNodeData.value.parameter_set_id = selectedNodeParamSetId.value
      selectedNodeData.value.parameter_overrides = { ...selectedNodeOverrides.value }
    }
  }

  async function saveAsNewParamSet() {
    if (!canCreateParamSet.value) return
    const schema = agentParamSchema(selectedNodeData.value?.agent_id)
    if (!schema) return
    const name = prompt('Name for new parameter set:')
    if (!name?.trim()) return
    try {
      const resp = await api.POST('/api/v1/parameter-schemas/{schema_id}/sets', {
        params: { path: { schema_id: schema.id } },
        body: { name: name.trim(), description: null, values: selectedNodeOverrides.value },
      })
      if (resp.error) {
        console.warn('Failed to create param set:', formatApiError(resp.error))
        return
      }
      await loadParamSets()
    } catch (err: unknown) {
      console.warn('Failed to create param set:', err)
    }
  }

  async function loadParamSets() {
    const schema = agentParamSchema(selectedNodeData.value?.agent_id)
    if (!schema) return
    try {
      const resp = await api.GET('/api/v1/parameter-schemas/{schema_id}/sets', {
        params: { path: { schema_id: schema.id } },
      })
      if (resp.error) {
        console.warn('Failed to load param sets:', formatApiError(resp.error))
        return
      }
      if (resp.data) {
        const payload: { items?: ParameterSetRecord[] } = Array.isArray(resp.data) ? { items: resp.data } : resp.data
        paramSets.value = payload.items ?? []
      }
    } catch (e) {
      console.warn('Failed to load param sets:', e)
    }
  }

  return {
    connectorName,
    connectorNodeFiltersText,
    connectorNodeDataText,
    connectorNodeJsonError,
    loadConnectorNodeFields,
    ensureConnectorNodeBinding,
    connectorNodeInstanceOptions,
    connectorNodeOperationOptions,
    onConnectorNodeInstanceChange,
    onConnectorNodeOperationChange,
    onConnectorNodeResourceInput,
    onConnectorNodeJsonInput,
    nodeCapabilityScope,
    capabilityToolInput,
    capabilityContextInput,
    availableConnectorsForNode,
    outOfScopeConnectors,
    syncCapabilityScopeToNode,
    addCapabilityEntry,
    removeCapabilityEntry,
    resetCapabilityScope,
    syncNodeToFlow,
    bindAgentToSelectedNode,
    unboundAgentNodeLabels,
    paramSchemas,
    paramSets,
    selectedNodeParamSetId,
    selectedNodeOverrides,
    agentParamSchema,
    agentParamSchemaName,
    availableParamSets,
    paramSetOverridesKeys,
    paramDefByKey,
    paramDefLabel,
    paramSetOptions,
    BOOLEAN_OVERRIDE_OPTIONS,
    selectOverrideOptions,
    modelBackendOverrideOptions,
    schemaOverrideOptions,
    setOverride,
    onParamSetChange,
    saveAsNewParamSet,
    loadParamSets,
  }
}
