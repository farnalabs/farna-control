<template>
  <div class="page-wide">
    <div class="mx-auto max-w-3xl">
      <BackLink to="/library" :label="$t('views.LibraryPipelineWizard.back_to_library')" data-testid="library-wizard-back-link" />
      <button type="button"
        class="text-sm text-muted-foreground hover:text-foreground mb-2 mt-2 inline-flex items-center gap-1"
        @click="router.push({ name: 'library' })"
        data-testid="library-wizard-back"
      >
        <ArrowLeft class="h-4 w-4" aria-hidden="true" />
        {{ $t('views.LibraryPipelineWizard.back_to_library') }}
      </button>
      <PageHeader :title="$t('views.LibraryPipelineWizard.create_pipeline_from_template')" :subtitle="$t('views.LibraryPipelineWizard.subtitle')" />
    </div>

    <section class="mx-auto max-w-3xl py-8">
      <div v-if="loading" class="space-y-6" data-testid="library-wizard-loading-skeleton">
        <CardSkeleton class="p-6" :lines="3" />
        <CardSkeleton class="p-6" :lines="2" />
        <CardSkeleton class="p-6" :lines="1" />
      </div>

      <ErrorAlert v-else-if="error" :message="error" :on-retry="reload" class="mb-6" />

      <div v-else>
        <DataCard
          :title="primitive?.name"
          :description="primitive?.description ?? undefined"
          heading-level="h2"
          padding="lg"
          class="mb-6"
        >
          <div class="flex items-center gap-2 mb-4">
            <span
              v-for="tag in (primitive?.tags || []).slice(0, 5)"
              :key="tag"
              class="badge badge-tag"
            >
              {{ tag }}
            </span>
          </div>

          <div class="bg-muted rounded-lg p-4 text-sm text-foreground">
            <p><strong>{{ $t('views.LibraryPipelineWizard.author') }}</strong> {{ primitive?.author || '—' }}</p>
            <p><strong>{{ $t('views.LibraryPipelineWizard.version') }}</strong> {{ primitive?.version || '—' }}</p>
          </div>
        </DataCard>

        <!-- Sub-pipeline visualization for composites -->
        <DataCard
          v-if="subGraphNodes.length > 0"
          :title="$t('views.LibraryPipelineWizard.pipeline_visualisation')"
          :description="$t('views.LibraryPipelineWizard.sub_pipeline_internal')"
          heading-level="h3"
          padding="lg"
          class="mb-6"
        >
          <div class="h-72 rounded-lg border bg-card overflow-hidden">
            <VueFlow
              :nodes="subGraphNodes"
              :edges="subGraphEdges"
              :node-types="subNodeTypes"
              :default-edge-options="{ type: 'smoothstep', animated: false, style: { stroke: CANVAS_EDGE_STROKE } }"
              fit-view-on-init
              :nodes-draggable="false"
              :nodes-connectable="false"
              :elements-selectable="false"
            >
              <Background :gap="20" :size="1" />
              <template #node-agent="nodeProps">
                <div :class="['break-words rounded-lg border-2 border-library-wizard/60 bg-library-wizard/10 px-4 py-3 shadow-sm', PIPELINE_NODE_MAX_WIDTH_CLASS]">
                  <div class="font-brand-mono text-[11px] font-medium lowercase tracking-wide text-library-wizard-soft">{{ $t('views.LibraryPipelineWizard.agent') }}</div>
                  <div class="text-sm font-semibold text-foreground">{{ nodeProps.data.label }}</div>
                </div>
              </template>
            </VueFlow>
          </div>
        </DataCard>

        <DataCard
          :title="$t('views.LibraryPipelineWizard.pipeline_configuration')"
          heading-level="h3"
          padding="lg"
          class="mb-6"
        >
          <div class="space-y-4">
            <div>
              <Field id="librarypipelinewizard-field-2" :label="$t('views.LibraryPipelineWizard.pipeline_name')" label-class="block text-sm font-medium text-foreground mb-1">
                <Input
                  v-model="pipelineName"
                  type="text"
                  class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  :placeholder="$t('views.LibraryPipelineWizard.primitivename_pipeline_from_template')"
                  data-testid="library-wizard-pipeline-name"
                />
              </Field>
            </div>

            <div>
              <label for="librarypipelinewizard-field-1" class="block text-sm font-medium text-foreground mb-1">{{ $t('views.LibraryPipelineWizard.description') }}</label>
              <textarea id="librarypipelinewizard-field-1"
                v-model="pipelineDescription"
                rows="3"
                class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                :placeholder="$t('views.LibraryPipelineWizard.primitivedescription_pipeline_created_from_library_template')"
                data-testid="library-wizard-description"
              />
            </div>

            <div v-if="showModelBackendSelect">
              <label for="librarypipelinewizard-field-3" class="block text-sm font-medium text-foreground mb-1">
                {{ $t('views.LibraryPipelineWizard.model_backend') }}
              </label>
              <AppSelect
                id="librarypipelinewizard-field-3"
                v-model="selectedModelBackendId"
                :options="modelBackendOptions"
                option-label="label"
                option-value="value"
                :placeholder="$t('views.LibraryPipelineWizard.model_backend_placeholder')"
                :label="$t('views.LibraryPipelineWizard.model_backend')"
                aria-required="true"
                aria-describedby="librarypipelinewizard-field-3-help"
                class="w-full"
                data-testid="library-wizard-model-backend"
              />
              <p id="librarypipelinewizard-field-3-help" class="mt-1 text-xs text-muted-foreground">
                {{ $t('views.LibraryPipelineWizard.model_backend_help') }}
              </p>
            </div>
          </div>
        </DataCard>

        <DataCard
          :title="$t('views.LibraryPipelineWizard.ownership')"
          :description="$t('views.LibraryPipelineWizard.choose_who_this_pipeline_belongs_to_orgwide_pipelines_are_vi')"
          heading-level="h3"
          padding="lg"
          class="mb-6"
        >
          <OwnershipPicker v-model="ownership" :label="$t('views.LibraryPipelineWizard.owner')" />
        </DataCard>

        <DataCard
          v-if="templateAgents.length > 0"
          :title="$t('views.LibraryPipelineWizard.template_agents', { count: templateAgents.length })"
          heading-level="h3"
          padding="lg"
          class="mb-6"
        >
          <div class="space-y-3">
            <div
              v-for="(agent, i) in templateAgents"
              :key="i"
              class="flex items-start gap-3 p-3 bg-muted rounded-lg"
            >
              <div class="w-6 h-6 rounded-full badge badge-context-blue flex items-center justify-center shrink-0">
                {{ i + 1 }}
              </div>
              <div>
                <p class="text-sm font-medium text-foreground">{{ agent.name }}</p>
                <p v-if="agent.description" class="text-xs text-muted-foreground mt-0.5">{{ agent.description }}</p>
                <div class="flex gap-2 mt-1">
                  <span
                    v-for="ref in (agent.connector_type_refs || [])"
                    :key="ref.connector_type"
                    class="badge badge-context-purple"
                  >
                    {{ ref.connector_type }}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </DataCard>

        <div class="flex items-center gap-3">
          <Button :disabled="createDisabled" class="px-6 py-2.5" @click="createPipeline" data-testid="library-wizard-create">
            {{ creating ? $t('views.LibraryPipelineWizard.creating') : $t('views.LibraryPipelineWizard.create_pipeline') }}
          </Button>
          <Button variant="secondary"
            class="px-6 py-2.5 border border-input bg-background text-foreground text-sm font-medium rounded-lg hover:bg-accent transition-colors"
            @click="router.push({ name: 'library' })"
            data-testid="library-wizard-cancel"
          >
            {{ $t('views.LibraryPipelineWizard.cancel') }}
          </Button>
        </div>

        <Notice
          v-if="result"
          variant="success"
          :icon="false"
          class="mt-6"
        >
          <p class="font-medium">{{ $t('views.LibraryPipelineWizard.pipeline_created') }}</p>
          <p class="text-sm mt-1">
            {{ $t('views.LibraryPipelineWizard.pipeline_ready', { name: result.name }) }}
             <a :href="`/pipelines/${result.id}/editor`" class="underline font-medium" data-testid="library-wizard-view-pipeline">{{ $t('views.LibraryPipelineWizard.view_pipeline') }}</a>
          </p>
        </Notice>

        <ErrorAlert v-if="createError" :message="createError" :on-retry="createPipeline" class="mt-6" />
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import Button from '../components/ui/Button.vue'
import { useDataFetch } from '../composables/useDataFetch'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import DataCard from '../components/ui/DataCard.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import OwnershipPicker from '../components/OwnershipPicker.vue'
import type { OwnershipValue } from '../components/OwnershipPicker.vue'
import BackLink from '../components/BackLink.vue'
import { useCurrentUser } from '../composables/useCurrentUser'
import { ArrowLeft } from '@lucide/vue'
import { VueFlow } from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import { layoutNodes } from '../utils/graph-layout'
import { PIPELINE_NODE_MAX_WIDTH_CLASS } from '../components/pipeline/nodes/NodeRegistry'
import { CANVAS_EDGE_STROKE } from '../constants/canvas'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'

interface LibraryPrimitive {
  id: string
  primitive_type: string
  name: string
  description: string | null
  author: string
  version: string
  tags: string[]
  visibility: string
  content_json: {
    agents?: Array<{
      name: string
      description?: string
      prompt_template?: string
      connector_type_refs?: Array<{ connector_type: string }>
    }>
    graph_nodes?: Array<Record<string, unknown>>
    nodes?: unknown
    edges?: Array<Record<string, unknown>>
    sub_pipeline_graph_json?: {
      nodes: Array<{ id: string; node_type?: string; label?: string }>
      edges: Array<{ source: string; target: string; edge_type?: string }>
    }
  }
}

interface CreatePipelineResponse {
  id: string
  name: string
  description: string | null
  template_source_id: string
  agent_count: number
  edge_count: number
  ready_to_run: boolean
  created_at: string
  updated_at: string
}

interface ModelBackend {
  id: string
  organisation_id: string
  name: string
  display_name: string
  provider: string
  has_credentials: boolean
  visibility: string
  tier: string
  status: string
}

interface ModelBackendListResponse {
  items: ModelBackend[]
  total: number
}

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const { orgId } = useCurrentUser()

const primitiveId = route.params.id as string
const pipelineName = ref('')
const pipelineDescription = ref('')
const ownership = ref<OwnershipValue>({ owner_team_id: null, visibility: 'org' })
const creating = ref(false)
const createError = ref<string | null>(null)
const result = ref<CreatePipelineResponse | null>(null)
const modelBackends = ref<ModelBackend[]>([])
const selectedModelBackendId = ref<string | null>(null)
const templateNeedsCompanionAgent = ref(false)

const templateAgents = ref<Array<{ name: string; description?: string; connector_type_refs?: Array<{ connector_type: string }> }>>([])

const { loading, error, data: primitive, load: reload } = useDataFetch<LibraryPrimitive>(
  () => api.GET('/api/v1/libraries/{primitive_id}', {
    params: { path: { primitive_id: primitiveId } },
  }),
  { immediate: true },
)

// A companion agent (and therefore a model-backend choice) is materialised only
// for a workflow whose graph names agent steps by slug; a pipeline template's
// agent definitions are not materialised by this create path.
function templateReferencesAgentSteps(p: LibraryPrimitive): boolean {
  if (p.primitive_type !== 'workflow') return false
  const nodes = p.content_json.nodes
  if (!Array.isArray(nodes)) return false
  return nodes.some((node) => {
    if (typeof node !== 'object' || node === null) return false
    const agent = (node as { agent?: unknown }).agent
    return typeof agent === 'string' && agent.length > 0
  })
}

// Mirrors the backend's _model_backend_eligibility_error and the template
// companion-agent suitability rule: same organisation, active, not in_dev, with
// credentials, and not team-private (the created pipeline is org-owned, so a
// team-visibility backend is a team mismatch).
function isUsableModelBackend(backend: ModelBackend): boolean {
  return backend.organisation_id === orgId.value
    && backend.visibility !== 'team'
    && backend.status === 'active'
    && backend.tier !== 'in_dev'
    && backend.has_credentials
}

const usableModelBackends = computed(() => modelBackends.value.filter(isUsableModelBackend))

const modelBackendOptions = computed(() => usableModelBackends.value.map(backend => ({
  value: backend.id,
  label: `${backend.display_name || backend.name} (${backend.provider})`,
})))

const showModelBackendSelect = computed(
  () => templateNeedsCompanionAgent.value && usableModelBackends.value.length > 1,
)

const createDisabled = computed(
  () => creating.value || (showModelBackendSelect.value && !selectedModelBackendId.value),
)

// Best-effort: when the list cannot be read the wizard keeps the automatic
// path, and the create route's own refusal (if any) still surfaces through the
// failure ErrorAlert rather than being lost here.
async function loadModelBackends(): Promise<void> {
  try {
    const { data, error: backendError } = await api.GET('/api/v1/model-backends', {
      params: { query: { page: 1, page_size: 100 } },
    })
    if (backendError) {
      modelBackends.value = []
      return
    }
    modelBackends.value = (data as ModelBackendListResponse).items
  } catch {
    modelBackends.value = []
  }
}

void loadModelBackends()

watch(primitive, (p) => {
  if (p) {
    templateAgents.value = p.content_json?.agents ?? []
    pipelineName.value = `${p.name}`
    pipelineDescription.value = p.description ?? ''
    templateNeedsCompanionAgent.value = templateReferencesAgentSteps(p)
  } else {
    templateNeedsCompanionAgent.value = false
  }
}, { immediate: true })

const subGraphNodes = computed(() => {
  const sub = primitive.value?.content_json?.sub_pipeline_graph_json
  if (!sub) return []
  return layoutNodes(sub.nodes, sub.edges)
})

const subGraphEdges = computed(() => {
  const sub = primitive.value?.content_json?.sub_pipeline_graph_json
  if (!sub) return []
  const usedIds = new Set(subGraphNodes.value.map((n: { id: string }) => n.id))
  return sub.edges
    .filter(e => usedIds.has(e.source) && usedIds.has(e.target))
    .map(e => ({
      id: `${e.source}-${e.target}`,
      source: e.source,
      target: e.target,
      type: 'smoothstep',
    }))
})

const subNodeTypes = { agent: 'agent' }

async function createPipeline() {
  creating.value = true
  createError.value = null
  try {
    // openapi-fetch RESOLVES with { data, error } on 4xx/5xx — it does not
    // throw — so the HTTP-error branch must be handled here or createError
    // never surfaces and the view silently no-ops.
    const body: {
      name?: string
      description?: string
      model_backend_id?: string
      owner_team_id?: string | null
      visibility?: string
    } = {
      name: pipelineName.value || undefined,
      description: pipelineDescription.value || undefined,
      owner_team_id: ownership.value.owner_team_id,
      visibility: ownership.value.visibility,
    }
    if (selectedModelBackendId.value) {
      body.model_backend_id = selectedModelBackendId.value
    }
    const { data, error } = await api.POST('/api/v1/libraries/{primitive_id}/create-pipeline', {
      params: { path: { primitive_id: primitiveId } },
      body,
    })
    if (error) {
      createError.value = formatApiError(error)
    } else {
      result.value = data as unknown as CreatePipelineResponse
    }
  } catch (e) {
    createError.value = e instanceof Error ? e.message : t('views.LibraryPipelineWizard.failed_to_create_pipeline')
  } finally {
    creating.value = false
  }
}
</script>
