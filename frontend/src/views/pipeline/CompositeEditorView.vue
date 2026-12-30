<template>
  <BackLink to="/library" :label="$t('views.CompositeEditorView.back_to_library')" />
  <div class="relative flex h-[calc(100vh-3.5rem)] h-chrome-dvh">
    <div v-if="loading" class="flex flex-1 flex-col gap-4 p-6">
      <!-- The live region carries only the loading status; the skeleton
           blocks are layout, not phrasing content, so they are siblings. -->
      <output class="sr-only" aria-live="polite">{{ $t('views.CompositeEditorView.loading_canvas') }}</output>
      <div class="flex flex-1 flex-col gap-4" aria-busy="true">
        <SkeletonBlock height-class="h-8 w-64" />
        <SkeletonBlock height-class="flex-1 w-full" />
      </div>
    </div>

    <div v-else-if="pageError" class="flex flex-1 items-center justify-center p-6">
      <ErrorAlert :message="pageError" :on-retry="retry" />
    </div>

    <template v-else>
      <!-- Toolbar -->
      <div class="absolute left-4 top-4 z-10 flex items-center gap-2 rounded-lg border bg-card px-3 py-2 shadow-sm">
        <h2 class="text-sm font-semibold">{{ compositeName || '—' }}</h2>
        <span class="mx-2 h-4 w-px bg-border" aria-hidden="true" />
        <button type="button"
          v-if="canManage"
          data-testid="composite-editor-save-as"
          class="rounded-md bg-action-build px-3 py-1 text-xs font-medium text-white hover:bg-action-build-hover"
          @click="openSaveAsDialog"
        >
          {{ $t('views.CompositeEditorView.save_as_composite_action') }}
        </button>
        <Button size="small" class="text-xs" data-testid="composite-editor-ports-toggle" @click="showPortPanel = !showPortPanel">
          {{ showPortPanel ? $t('views.CompositeEditorView.hide_ports') : $t('views.CompositeEditorView.ports') }}
        </Button>
        <button type="button"
          v-if="canManage"
          data-testid="composite-editor-publish"
          class="rounded-md bg-green-700 px-3 py-1 text-xs font-medium text-white hover:bg-green-600"
          @click="showPublishFlow = true"
        >
          {{ $t('views.CompositeEditorView.publish') }}
        </button>
      </div>

      <!-- Vue Flow Canvas -->
      <div ref="canvasHostRef" class="relative flex-1" tabindex="-1">
        <VueFlow
          v-model:nodes="flowNodes"
          v-model:edges="flowEdges"
          :node-types="nodeTypes"
          :default-edge-options="{ type: 'smoothstep', animated: false, style: { stroke: CANVAS_EDGE_STROKE } }"
          fit-view-on-init
          @node-click="onNodeClick"
          @edge-click="onEdgeClick"
          @pane-click="onPaneClick"
        >
          <Background :gap="20" :size="1" />
          <!-- Accessible button names for the zoom/fit controls live in one
               place: components/shared/FlowControls.vue (FAR-740). -->
          <FlowControls :show-interactive="false" />
          <template #node-manual="nodeProps">
            <div :class="['break-words rounded-lg border-2 border-warning/60 bg-warning/10 px-4 py-2 shadow-sm', PIPELINE_NODE_MAX_WIDTH_CLASS]">
              <div class="font-brand-mono text-[11px] font-medium lowercase tracking-wide text-warning-text">{{ $t('views.CompositeEditorView.node_manual_badge') }}</div>
              <div class="text-sm font-semibold">{{ nodeProps.data.label }}</div>
            </div>
          </template>
          <template #node-agent="nodeProps">
            <div :class="['break-words rounded-lg border-2 border-primary/60 bg-primary/10 px-4 py-2 shadow-sm', PIPELINE_NODE_MAX_WIDTH_CLASS]">
              <div class="font-brand-mono text-[11px] font-medium lowercase tracking-wide text-primary-text">{{ $t('views.CompositeEditorView.node_agent_badge') }}</div>
              <div class="text-sm font-semibold">{{ nodeProps.data.label }}</div>
            </div>
          </template>
          <template #node-composite="nodeProps">
            <div :class="['break-words rounded-lg border-2 border-node-composite/60 bg-node-composite/10 px-4 py-2 shadow-sm', PIPELINE_NODE_MAX_WIDTH_CLASS]">
              <div class="font-brand-mono text-[11px] font-medium lowercase tracking-wide text-node-composite-text">{{ $t('views.CompositeEditorView.node_composite_badge') }}</div>
              <div class="text-sm font-semibold">{{ nodeProps.data.label }}</div>
            </div>
          </template>
          <!-- FAR-1141: dispatch nodes get their own canvas badge so they never
               render as AGENT. Display only — no authoring controls. -->
          <template #node-dispatch="nodeProps">
            <div :class="['break-words rounded-lg border-2 border-node-dispatch/60 bg-node-dispatch/10 px-4 py-2 shadow-sm', PIPELINE_NODE_MAX_WIDTH_CLASS]">
              <div class="font-brand-mono text-[11px] font-medium lowercase tracking-wide text-node-dispatch-text">{{ $t('views.CompositeEditorView.node_dispatch_badge') }}</div>
              <div class="text-sm font-semibold">{{ nodeProps.data.label }}</div>
            </div>
          </template>
        </VueFlow>
      </div>

      <!-- eslint-disable-next-line vuejs-accessibility/no-static-element-interactions --><!-- mobile node sheet: a role="dialog" container whose Escape/Tab focus-trap needs the keydown handler -->
      <aside
        v-if="selectedNodeData"
        ref="nodePanelRef"
        v-bind="sheetDialogAttrs(NODE_SHEET_TITLE_ID)"
        data-testid="composite-editor-node-panel"
        class="w-96 overflow-y-auto overscroll-contain border-l bg-card p-4 max-md:absolute max-md:inset-0 max-md:z-40 max-md:w-auto max-md:border-l-0"
        @keydown.capture="onSheetKeydown"
      >
        <div class="mb-4 flex items-center justify-between">
          <h2 :id="NODE_SHEET_TITLE_ID" class="text-sm font-semibold">{{ $t('views.CompositeEditorView.node_properties') }}</h2>
          <Button
            type="button"
            size="small"
            data-testid="composite-editor-node-close"
            :aria-label="$t('common.close')"
            @click="clearSelectedNode"
          >{{ $t('common.close') }}</Button>
        </div>
        <dl class="space-y-4 text-sm">
          <div>
            <dt class="text-muted-foreground text-xs uppercase tracking-wider">{{ $t('views.CompositeEditorView.node_id_label') }}</dt>
            <dd class="font-mono text-xs text-muted-foreground break-all select-all">{{ shortId(selectedNodeId) }}</dd>
          </div>
          <div>
            <dt class="text-muted-foreground text-xs uppercase tracking-wider">{{ $t('views.CompositeEditorView.node_type_label') }}</dt>
            <dd>{{ nodeTypeLabel(selectedNodeType) }}</dd>
          </div>
          <NodeRunnerSection
            v-if="showNodeRunnerControl && (selectedNodeType === 'sandbox_agent' || selectedNodeType === 'composite')"
            :node-id="selectedNodeId"
            :node-type="selectedNodeType"
            :environment-profile-id="selectedNodeEnvironmentProfileId"
            :pipeline-default-profile-id="pipelineDefaultProfileId"
            :enclosing-composite-scopes="enclosingCompositeScopes"
            :profiles="environmentProfilesStore.profiles"
            :read-only="!canManage"
            :save-error="runnerSaveError"
            :run-error="null"
            :snapshot-pins="null"
            :profiles-error="environmentProfilesStore.error"
            @update:environment-profile-id="updateSelectedNodeEnvironmentProfile"
            @retry-profiles="retryEnvironmentProfiles"
          />
        </dl>
        <output
          v-if="runnerSaveStatus"
          class="mt-3 block text-xs text-muted-foreground"
          aria-live="polite"
          data-testid="composite-editor-runner-status"
        >{{ runnerSaveStatus }}</output>
        <p
          v-if="runnerSaveError && !runnerErrorShownInline"
          role="alert"
          class="mt-3 break-words text-xs text-destructive"
          data-testid="composite-editor-runner-error"
        >{{ $t('views.CompositeEditorView.runner_save_failed', { error: runnerSaveError }) }}</p>
      </aside>

      <!-- Port Definition Panel -->
      <aside v-if="showPortPanel" class="w-96 overflow-y-auto border-l bg-card p-4">
        <PortDefinitionPanel
          :ports="ports"
          :node-ids="flowNodeIds"
          :nodes="rawNodes"
          @update:ports="onPortsUpdate"
        />
      </aside>
    </template>

    <!-- Save as composite dialog -->
    <FormDialog
      v-model:open="showSaveAsComposite"
      :title="$t('views.CompositeEditorView.save_as_composite')"
      :confirm-text="$t('views.CompositeEditorView.save')"
      :confirm-loading-text="$t('views.CompositeEditorView.saving')"
      :loading="saving"
      :confirm-disabled="!saveAsName"
      width="32rem"
      cancel-test-id="composite-save-as-cancel"
      confirm-test-id="composite-save-as-submit"
      @confirm="handleSaveAs"
    >
      <div class="space-y-4">
        <div>
          <Field id="compositeeditorview-field-2" :label="$t('views.CompositeEditorView.name')">
            <Input
              v-model="saveAsName"
              data-testid="composite-save-as-name"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
              :placeholder="$t('views.CompositeEditorView.name_placeholder')"
            />
          </Field>
        </div>
        <div>
          <label for="compositeeditorview-field-1" class="mb-1 block text-sm font-medium">{{ $t('views.CompositeEditorView.description') }}</label>
          <textarea id="compositeeditorview-field-1"
            v-model="saveAsDescription"
            data-testid="composite-save-as-description"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
            rows="3"
            :placeholder="$t('views.CompositeEditorView.description_placeholder')"
          />
        </div>
        <!-- retry = click Save again; no separate loader -->
        <ErrorAlert v-if="saveAsError" role="alert" :message="saveAsError" :retryable="false" />
      </div>
    </FormDialog>

    <!-- Publish Composite Flow -->
    <PublishCompositeFlow
      v-if="showPublishFlow"
      :composite-id="compositeId"
      :ports="ports"
      @close="showPublishFlow = false"
      @published="onPublished"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, shallowRef, computed, watch } from 'vue'
import { useMediaQuery } from '@vueuse/core'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { VueFlow } from '@vue-flow/core'
import type { Node as FlowNode, Edge as FlowEdge } from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import BackLink from '../../components/BackLink.vue'
import { PIPELINE_NODE_MAX_WIDTH_CLASS } from '../../components/pipeline/nodes/NodeRegistry'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import FormDialog from '../../components/shared/FormDialog.vue'
import FlowControls from '../../components/shared/FlowControls.vue'
import SkeletonBlock from '../../components/shared/SkeletonBlock.vue'
import { useDataFetch } from '../../composables/useDataFetch'
import { FOCUSABLE_SELECTOR, trapTabInElement } from '../../composables/useFocusTrap'
import { shortId } from '../../utils/format'
import { CANVAS_EDGE_STROKE } from '../../constants/canvas'
import PortDefinitionPanel from '../../components/pipeline/composite/PortDefinitionPanel.vue'
import PublishCompositeFlow from '../../components/pipeline/composite/PublishCompositeFlow.vue'
import type { ParameterPort } from '../../types/pipeline'
import { formatApiError, throwOnError } from '../../lib/api/formatError'
import { api } from '../../lib/api/client'
import { useCurrentUser } from '../../composables/useCurrentUser'
import Field from '../../components/ui/Field.vue'
import Input from '../../components/ui/Input.vue'
import Button from 'primevue/button'
import NodeRunnerSection from '../../components/pipeline/NodeRunnerSection.vue'
import {
  normalizeRunnerProfileId,
  resolveCompositeRunnerScope,
  resolveSandboxNodeRunner,
  selectNodeRunnerServerError,
  type CompositeRunnerScope,
  type RunnerResolution,
} from '../../components/pipeline/nodeRunner'
import { usePlanStore } from '../../stores/planStore'
import { useEnvironmentProfilesStore } from '../../stores/environmentProfiles'
import { runnerProfileLabel } from '../../lib/runnerTiers'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const compositeId = route.params.id as string

// composite-template create/update/publish require pipeline.create/update
// (operator); hide the write controls from viewers/runners (SECURITY #1461).
const { isOperator } = useCurrentUser()
const canManage = isOperator

// Backend shapes carried through the editor adapter. Declared as `type` (not
// `interface`) so they carry an implicit index signature and stay assignable to
// the `Record<string, unknown>` node list the PortDefinitionPanel consumes.
type CompositeBackendNode = {
  id: string
  node_type: string
  label?: string | null
  position?: { x: number; y: number }
}
type CompositeBackendEdge = {
  id?: string
  source_node_id: string
  target_node_id: string
  edge_type?: string
}
type CompositePortWire = {
  id: string
  name: string
  label: string
  description?: string | null
  type?: ParameterPort['type']
  required?: boolean
  default_value?: unknown
  multiline?: boolean
  options: ParameterPort['options']
}

const compositeName = ref('')
// shallowRef: VueFlow nodes/edges are a recursive type; a deep `ref` makes Vue's
// UnwrapRef blow up ("type instantiation excessively deep"). The arrays are
// replaced wholesale on load, so shallow reactivity is sufficient.
const flowNodes = shallowRef<FlowNode[]>([])
const flowEdges = shallowRef<FlowEdge[]>([])
const rawNodes = ref<Record<string, unknown>[]>([])
const rawEdges = ref<Record<string, unknown>[]>([])
const selectedNodeData = ref<Record<string, unknown> | null>(null)
const runnerSaveStatus = ref<string | null>(null)
const runnerSaveError = ref<string | null>(null)
const DESKTOP_MEDIA_QUERY = '(min-width: 768px)'
const isDesktopViewport = useMediaQuery(DESKTOP_MEDIA_QUERY)
const isMobileSheet = computed(() => !isDesktopViewport.value)
const NODE_SHEET_TITLE_ID = 'composite-editor-node-sheet-title'
const nodePanelRef = ref<HTMLElement | null>(null)
const canvasHostRef = ref<HTMLElement | null>(null)
let sheetReturnFocus: HTMLElement | null = null
const planStore = usePlanStore()
const environmentProfilesStore = useEnvironmentProfilesStore()
const showEnvironmentProfileControl = computed(() => planStore.featureEnabled('environment_profiles'))
const showNodeRunnerControl = computed(
  () => showEnvironmentProfileControl.value && planStore.featureEnabled('node_environment_profile_binding'),
)
const selectedNodeId = computed(() => (typeof selectedNodeData.value?.id === 'string' ? selectedNodeData.value.id : ''))
const selectedNodeType = computed(() =>
  typeof selectedNodeData.value?.node_type === 'string' ? selectedNodeData.value.node_type : '',
)
const selectedNodeEnvironmentProfileId = computed(() =>
  normalizeRunnerProfileId(selectedNodeData.value?.environment_profile_id),
)
const pipelineDefaultProfileId = computed(() =>
  typeof route.query?.pipeline_default_profile_id === 'string'
    ? normalizeRunnerProfileId(route.query.pipeline_default_profile_id)
    : null,
)
const enclosingCompositeScopes = computed<CompositeRunnerScope[]>(() => {
  const profileId =
    typeof route.query?.composite_profile_id === 'string'
      ? normalizeRunnerProfileId(route.query.composite_profile_id)
      : null
  if (!profileId) return []
  const nodeId = typeof route.query?.composite_node_id === 'string' ? route.query.composite_node_id : null
  return [{ nodeId, environmentProfileId: profileId }]
})
const selectedNodeRunnerResolution = computed<RunnerResolution>(() => {
  if (selectedNodeType.value === 'composite') {
    return resolveCompositeRunnerScope({
      environmentProfileId: selectedNodeEnvironmentProfileId.value,
      enclosingComposites: enclosingCompositeScopes.value,
      pipelineDefaultProfileId: pipelineDefaultProfileId.value,
    })
  }
  return resolveSandboxNodeRunner({
    environmentProfileId: selectedNodeEnvironmentProfileId.value,
    enclosingComposites: enclosingCompositeScopes.value,
    pipelineDefaultProfileId: pipelineDefaultProfileId.value,
  })
})
const selectedNodeEffectiveProfileName = computed(() => {
  const profileId = selectedNodeRunnerResolution.value.profileId
  if (!profileId) return null
  return environmentProfilesStore.profiles.find((profile) => profile.id === profileId)?.name ?? null
})
const runnerErrorShownInline = computed(() => {
  if (!runnerSaveError.value) return false
  if (!showNodeRunnerControl.value) return false
  if (selectedNodeType.value !== 'sandbox_agent' && selectedNodeType.value !== 'composite') return false
  return (
    selectNodeRunnerServerError({
      nodeId: selectedNodeId.value,
      effectiveSource: selectedNodeRunnerResolution.value.source,
      effectiveProfileId: selectedNodeRunnerResolution.value.profileId,
      effectiveProfileName: selectedNodeEffectiveProfileName.value,
      saveError: runnerSaveError.value,
      validationIssues: [],
    }) !== null
  )
})
watch(
  showNodeRunnerControl,
  (show) => {
    if (show && environmentProfilesStore.profiles.length === 0) {
      void environmentProfilesStore.fetchProfiles()
    }
  },
  { immediate: true },
)
const ports = ref<ParameterPort[]>([])
const showPortPanel = ref(true)
const showSaveAsComposite = ref(false)
const showPublishFlow = ref(false)
const saveAsName = ref('')
const saveAsDescription = ref('')
const saveAsError = ref<string | null>(null)
const saving = ref(false)

// FormDialog (PrimeVue Dialog) owns the modal semantics — backdrop, focus
// trap and Escape — so these helpers only toggle the open state.
function openSaveAsDialog(): void {
  showSaveAsComposite.value = true
}

function closeSaveAsDialog(): void {
  showSaveAsComposite.value = false
}

const nodeTypes = { agent: 'agent', manual: 'manual', composite: 'composite', dispatch: 'dispatch' }

const flowNodeIds = computed(() => flowNodes.value.map((n) => n.id))

function resolveNodeType(nodeType: string): string {
  if (nodeType === 'manual') return 'manual'
  if (nodeType === 'composite') return 'composite'
  // FAR-1141: a dispatch node inside a composite keeps its own type — it must
  // never collapse into the generic `agent` node.
  if (nodeType === 'dispatch') return 'dispatch'
  return 'agent'
}

function convertBackendNode(n: CompositeBackendNode): FlowNode {
  const nodeType = resolveNodeType(n.node_type)
  return {
    id: n.id,
    type: nodeType,
    position: n.position || { x: 0, y: 0 },
    data: { label: n.label || t('views.CompositeEditorView.node_default_label', { id: shortId(n.id) }) },
  }
}

function convertBackendEdge(e: CompositeBackendEdge, i: number): FlowEdge {
  return {
    id: e.id || `edge-${i}`,
    source: e.source_node_id,
    target: e.target_node_id,
    type: 'smoothstep',
    data: { edge_type: e.edge_type || 'normal' },
  }
}

const { loading, error: pageError, load: retry } = useDataFetch(
  async () => {
    const [templateResp, editorResp] = await Promise.all([
      api.GET('/api/v1/composite-templates/{template_id}', {
        params: { path: { template_id: compositeId } },
      }).catch(() => ({ data: null, error: undefined })),
      api.GET('/api/v1/composite-templates/{template_id}/editor', {
        params: { path: { template_id: compositeId } },
      }).catch(() => ({ data: null, error: undefined })),
    ])
    // openapi-fetch RESOLVES a non-2xx as `{ error }` instead of throwing, so
    // the `.catch` guards above only cover transport rejections. Surface an
    // HTTP error through useDataFetch's error channel (pageError + Retry)
    // instead of silently rendering an empty composite.
    if (templateResp?.error) throw new Error(formatApiError(templateResp.error))
    if (editorResp?.error) throw new Error(formatApiError(editorResp.error))
    const templateData = templateResp?.data ?? null
    const editorData = editorResp?.data ?? null

    const template = templateData
    const editor = editorData

    compositeName.value = template?.name ?? ''
    ports.value = ((template?.parameter_ports_json ?? []) as CompositePortWire[]).map((p) => ({
      id: p.id,
      name: p.name,
      label: p.label,
      description: p.description,
      type: p.type || 'string',
      required: p.required || false,
      // Canonical ParameterPort field names — the port object is round-tripped
      // by handleSaveAs, which reads default_value/multiline/options, so every
      // stored field must survive the load mapping (save-as data loss fix).
      default_value: p.default_value,
      multiline: p.multiline || false,
      options: p.options ?? null,
    })) as ParameterPort[]
    rawNodes.value = editor?.nodes ?? []
    rawEdges.value = editor?.edges ?? []
    flowNodes.value = (rawNodes.value as CompositeBackendNode[]).map(convertBackendNode)
    flowEdges.value = (rawEdges.value as CompositeBackendEdge[]).map((edge, i) => convertBackendEdge(edge, i))

    // useDataFetch's queryFn returns `result.data`; vue-query rejects an
    // undefined query result ("data is undefined"), so always resolve with a
    // data payload.
    return { data: {} }
  },
  { initialValue: {} },
)

function onNodeClick(event?: { node?: { id?: string } | null }) {
  const nodeId = event?.node?.id
  selectedNodeData.value = nodeId ? rawNodes.value.find((node) => node.id === nodeId) ?? null : null
  runnerSaveStatus.value = null
  runnerSaveError.value = null
}

function onEdgeClick() {
  // Edge selection handled by parent if needed
}

function clearSelectedNode() {
  selectedNodeData.value = null
  runnerSaveStatus.value = null
  runnerSaveError.value = null
}

function onPaneClick() {
  clearSelectedNode()
}

function sheetDialogAttrs(titleId: string): Record<string, string> {
  return isMobileSheet.value
    ? { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, tabindex: '-1' }
    : {}
}

function onSheetKeydown(event: KeyboardEvent) {
  if (!isMobileSheet.value) return
  if (event.key === 'Escape') {
    event.preventDefault()
    clearSelectedNode()
    return
  }
  if (event.key !== 'Tab') return
  const panel = nodePanelRef.value
  if (!panel) return
  trapTabInElement(event, panel)
}

watch(
  [selectedNodeData, isMobileSheet],
  () => {
    if (!isMobileSheet.value) return
    const panel = nodePanelRef.value
    if (!panel) {
      sheetReturnFocus?.focus()
      sheetReturnFocus = null
      return
    }
    if (!panel.contains(document.activeElement)) {
      const active = document.activeElement as HTMLElement | null
      sheetReturnFocus = active && active !== document.body ? active : canvasHostRef.value
      const firstControl = panel.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)
      ;(firstControl ?? panel).focus()
    }
  },
  { flush: 'post' },
)

function nodeTypeLabel(nodeType: string): string {
  if (nodeType === 'manual') return t('views.PipelineEditorView.manual')
  if (nodeType === 'sandbox_agent') return t('views.PipelineEditorView.sandbox_agent')
  if (nodeType === 'composite') return t('views.CompositeEditorView.node_type_composite')
  if (nodeType === 'router') return t('views.PipelineEditorView.node_router_label')
  if (nodeType === 'hitl') return t('views.PipelineEditorView.node_hitl_label')
  if (nodeType === 'dispatch') return t('views.PipelineEditorView.node_dispatch_label')
  if (nodeType === 'connector') return t('views.PipelineEditorView.node_connector_label')
  if (nodeType === 'agent') return t('views.PipelineEditorView.node_type_agent')
  return t('views.CompositeEditorView.node_type_unknown')
}

function syncRawNodePositionsFromFlow(): Map<string, { x: number; y: number }> {
  const positions = new Map<string, { x: number; y: number }>()
  for (const node of flowNodes.value) {
    positions.set(node.id, { x: node.position.x, y: node.position.y })
  }
  for (const raw of rawNodes.value) {
    const id = typeof raw.id === 'string' ? raw.id : ''
    const position = positions.get(id)
    if (position) raw.position = { ...position }
  }
  return positions
}

function retryEnvironmentProfiles(): void {
  void environmentProfilesStore.fetchProfiles()
}

function profileLabelForId(id: string): string {
  const profile = environmentProfilesStore.profiles.find((candidate) => candidate.id === id)
  if (!profile) return id
  return runnerProfileLabel(profile.name, profile.provider_type, (key) => t(key))
}

function restoreNodeEnvironmentProfile(node: Record<string, unknown>, previous: unknown) {
  if (previous === undefined) {
    delete node.environment_profile_id
    return
  }
  node.environment_profile_id = previous
}

async function updateSelectedNodeEnvironmentProfile(value: string | null) {
  if (!canManage.value) return
  const node = selectedNodeData.value
  if (!node) return
  const previous = node.environment_profile_id
  node.environment_profile_id = value
  const livePositions = syncRawNodePositionsFromFlow()
  runnerSaveStatus.value = null
  runnerSaveError.value = null
  try {
    const { data, error } = await api.PUT('/api/v1/composite-templates/{template_id}/editor', {
      params: { path: { template_id: compositeId } },
      body: { nodes: rawNodes.value, edges: rawEdges.value },
    })
    if (error) {
      restoreNodeEnvironmentProfile(node, previous)
      runnerSaveError.value = formatApiError(error)
      return
    }
    const saved = data as { nodes?: Record<string, unknown>[]; edges?: Record<string, unknown>[] } | undefined
    if (saved?.nodes) rawNodes.value = saved.nodes
    if (saved?.edges) rawEdges.value = saved.edges
    const currentPositions = new Map<string, { x: number; y: number }>()
    for (const flowNode of flowNodes.value) {
      currentPositions.set(flowNode.id, { x: flowNode.position.x, y: flowNode.position.y })
    }
    for (const raw of rawNodes.value) {
      const id = typeof raw.id === 'string' ? raw.id : ''
      const position = currentPositions.get(id) ?? livePositions.get(id)
      if (position) raw.position = { ...position }
    }
    flowNodes.value = (rawNodes.value as CompositeBackendNode[]).map(convertBackendNode)
    flowEdges.value = (rawEdges.value as CompositeBackendEdge[]).map((edge, i) => convertBackendEdge(edge, i))
    selectedNodeData.value = rawNodes.value.find((candidate) => candidate.id === node.id) ?? null
    runnerSaveStatus.value = value
      ? t('views.CompositeEditorView.runner_saved', { label: profileLabelForId(value) })
      : t('views.CompositeEditorView.runner_cleared')
  } catch (e: unknown) {
    restoreNodeEnvironmentProfile(node, previous)
    runnerSaveError.value = formatApiError(e)
  }
}

function onPortsUpdate(updatedPorts: ParameterPort[]) {
  ports.value = updatedPorts
}

async function handleSaveAs() {
  if (!saveAsName.value) return
  syncRawNodePositionsFromFlow()
  saving.value = true
  saveAsError.value = null
  try {
    throwOnError(await api.POST('/api/v1/composite-templates', {
      body: {
        name: saveAsName.value,
        description: saveAsDescription.value || null,
        version: '1.0.0',
        sub_pipeline_graph_json: {
          nodes: rawNodes.value,
          edges: rawEdges.value,
        },
        parameter_ports_json: ports.value.map(p => ({
          id: p.id,
          name: p.name,
          label: p.label,
          description: p.description || null,
          type: p.type,
          required: p.required,
          default_value: p.default_value ?? null,
          multiline: p.multiline,
          options: p.options ?? null,
          target_injection: {
            mode: 'prompt_replace',
            node_id: '',
            injection_point: 'prompt_template',
          },
        })),
      },
    }))
    closeSaveAsDialog()
    router.push({ name: 'library' })
  } catch (e: unknown) {
    saveAsError.value = formatApiError(e)
  } finally {
    saving.value = false
  }
}

function onPublished() {
  showPublishFlow.value = false
  router.push({ name: 'library' })
}

</script>
