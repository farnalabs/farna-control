<template>
  <div class="page-wide py-8">
    <BackLink to="/agents" :label="$t('views.AgentDetailView.back_to_agents')" class="mb-2" data-testid="agent-detail-back-link" />
    <div v-if="loading" data-testid="agent-detail-loading" aria-live="polite"><LoadingSpinner /></div>
    <ErrorAlert v-else-if="error" :message="error" :on-retry="load" data-testid="agent-detail-error" />
    <template v-else-if="agent">
      <PageHeader :title="agent.name" :subtitle="agent.description || $t('views.AgentDetailView.subtitle')">
        <template #right>
          <div class="flex flex-wrap items-center gap-2">
            <Button data-testid="agent-detail-versions" variant="secondary" @click="openVersions">{{ $t('views.AgentDetailView.version_history') }}</Button>
            <Button v-if="canUpdate" data-testid="agent-detail-edit" @click="editAgent">{{ $t('views.AgentDetailView.edit') }}</Button>
            <span v-else-if="permissionsReady" class="self-center text-sm text-muted-foreground" data-testid="agent-detail-read-only">{{ $t('views.AgentDetailView.read_only') }}</span>
          </div>
        </template>
      </PageHeader>
      <div class="mt-6 grid gap-4 md:grid-cols-2">
        <BaseCard as="section" data-testid="agent-detail-summary">
          <CardHeader heading-level="h2" header-class="mb-3!" :title="$t('views.AgentDetailView.summary')" />
          <dl class="space-y-2 text-sm">
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.kind') }}</dt>
              <dd>{{ kindLabel(agent.kind) }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.current_version') }}</dt>
              <dd class="font-mono text-xs">
                <template v-if="agent.current_version_no != null">
                  {{ $t('views.AgentDetailView.version_number', { version: agent.current_version_no }) }}
                  <span v-if="agent.current_version_status" class="ms-1 rounded bg-muted px-1.5 py-0.5 font-sans">{{ statusLabel(agent.current_version_status) }}</span>
                </template>
                <template v-else>{{ $t('views.AgentDetailView.no_published_version') }}</template>
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.based_on') }}</dt>
              <dd class="font-mono text-xs">
                {{ agent.current_version_parent_no != null ? $t('views.AgentDetailView.version_number', { version: agent.current_version_parent_no }) : $t('common.not_available') }}
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.digest') }}</dt>
              <dd class="break-all font-mono text-xs">{{ digest || $t('common.not_available') }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.harness') }}</dt>
              <dd>{{ harnessLabel }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentDetailView.used_by') }}</dt>
              <dd>{{ usedByLabel }}</dd>
            </div>
          </dl>
        </BaseCard>
        <BaseCard as="section" data-testid="agent-detail-preview">
          <CardHeader heading-level="h2" header-class="mb-3!" :title="$t('views.AgentDetailView.preview')" />
          <pre class="max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{{ safePreview(previewText) }}</pre>
        </BaseCard>
      </div>
      <div class="mt-4 space-y-4">
        <AgentInheritanceSummary
          v-if="agent.kind === 'harness'"
          :preview="preview"
          :parent-label="parentLabel"
          :can-rebase="false"
        />
        <AgentResolvedPreview
          v-if="agent.kind === 'harness'"
          :preview="preview"
          :loading="previewLoading"
          :error="previewError"
          :on-retry="loadPreview"
        />
      </div>
    </template>
  </div>
</template>
<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import type { components } from '../../lib/api/client'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import BackLink from '../../components/BackLink.vue'
import AgentInheritanceSummary from '../../components/agents/AgentInheritanceSummary.vue'
import AgentResolvedPreview from '../../components/agents/AgentResolvedPreview.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../../components/shared/LoadingSpinner.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
import BaseCard from '../../components/ui/BaseCard.vue'
import Button from '../../components/ui/Button.vue'
import CardHeader from '../../components/ui/CardHeader.vue'
import { usePlanStore } from '../../stores/planStore'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import { asAgentPreviewView, type AgentPreviewView } from '../../composables/useAgentInheritance'

type Agent = components['schemas']['AgentResponse']
type AgentVersion = components['schemas']['AgentVersionResponse']

const route = useRoute()
const router = useRouter()
const { t, te } = useI18n()
const { kindLabel, safePreview } = useAgentDisplay()
const planStore = usePlanStore()
void planStore.fetchPermissions()

const agent = ref<Agent | null>(null)
const currentVersion = ref<AgentVersion | null>(null)
const preview = ref<AgentPreviewView | null>(null)
const previewLoading = ref(false)
const previewError = ref<string | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)
const permissionsReady = computed(() => planStore.permissionsSource !== 'none')
const canUpdate = computed(() => planStore.userPermissions.includes('agent.update'))

const digest = computed(() => currentVersion.value?.bundle_digest || currentVersion.value?.resolved_digest || agent.value?.current_version_digest || '')
const previewText = computed(() => currentVersion.value?.prompt_template ?? agent.value?.prompt_template ?? '')
const harnessLabel = computed(() => {
  if (agent.value?.kind !== 'harness') return t('views.AgentsListView.inline_llm')
  return currentVersion.value?.harness || agent.value.current_version_harness || t('common.not_available')
})
const usedByLabel = computed(() => {
  const count = agent.value?.used_by_count
  return count != null ? t('views.AgentDetailView.used_by_count', { count }) : t('common.not_available')
})
const parentLabel = computed(() => {
  const parentNo = currentVersion.value?.parent_version_no ?? agent.value?.current_version_parent_no
  if (parentNo == null) return ''
  const parentName =
    currentVersion.value?.parent_agent_name
    ?? agent.value?.current_version_parent_agent_name
    ?? ''
  if (parentName) return `${parentName} v${parentNo}`
  return t('views.AgentDetailView.parent_version_label', { version: parentNo })
})

function statusLabel(status: string): string {
  const key = `views.AgentVersionsView.status.${status}`
  return te(key) ? t(key) : status
}

async function loadPreview(): Promise<void> {
  const versionId = currentVersion.value?.id ?? agent.value?.current_version_id
  if (!versionId || agent.value?.kind !== 'harness') {
    preview.value = null
    previewError.value = null
    return
  }
  previewLoading.value = true
  previewError.value = null
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}/versions/{version_id}/preview', {
      params: { path: { agent_id: String(route.params.id), version_id: versionId } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    preview.value = asAgentPreviewView(response.data)
  } catch (err) {
    previewError.value = formatApiError(err)
    preview.value = null
  } finally {
    previewLoading.value = false
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  currentVersion.value = null
  preview.value = null
  previewError.value = null
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}', { params: { path: { agent_id: String(route.params.id) } } })
    if (response.error) throw new Error(formatApiError(response.error))
    agent.value = response.data ?? null
    const versionId = agent.value?.current_version_id
    if (versionId) {
      const versionResponse = await api.GET('/api/v1/agents/{agent_id}/versions/{version_id}', {
        params: { path: { agent_id: String(route.params.id), version_id: versionId } },
      })
      if (versionResponse.error) throw new Error(formatApiError(versionResponse.error))
      currentVersion.value = versionResponse.data ?? null
    }
    if (agent.value?.kind === 'harness' && versionId) {
      await loadPreview()
    }
  } catch (err) {
    error.value = formatApiError(err)
  } finally {
    loading.value = false
  }
}
function editAgent(): void { void router.push({ name: 'agent-edit', params: { id: route.params.id } }) }
function openVersions(): void { void router.push({ name: 'agent-versions', params: { id: route.params.id } }) }
void load()
</script>
