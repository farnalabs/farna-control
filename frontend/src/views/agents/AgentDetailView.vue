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
        <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-detail-summary">
          <h2 class="font-semibold">{{ $t('views.AgentDetailView.summary') }}</h2>
          <dl class="mt-3 space-y-2 text-sm">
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
        </section>
        <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-detail-preview">
          <h2 class="font-semibold">{{ $t('views.AgentDetailView.preview') }}</h2>
          <pre class="mt-3 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{{ safePreview(previewText) }}</pre>
        </section>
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
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../../components/shared/LoadingSpinner.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
import Button from '../../components/ui/Button.vue'
import { usePlanStore } from '../../stores/planStore'

type Agent = components['schemas']['AgentResponse']
type AgentVersion = components['schemas']['AgentVersionResponse']

const route = useRoute()
const router = useRouter()
const { t, te } = useI18n()
const planStore = usePlanStore()
void planStore.fetchPermissions()

const agent = ref<Agent | null>(null)
const currentVersion = ref<AgentVersion | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)
const permissionsReady = computed(() => planStore.permissionsSource !== 'none')
const canUpdate = computed(() => planStore.userPermissions.includes('agent.update'))

const digest = computed(() => currentVersion.value?.bundle_digest || currentVersion.value?.resolved_digest || agent.value?.current_version_digest || '')
const previewText = computed(() => currentVersion.value?.prompt_template ?? agent.value?.prompt_template ?? '')
const harnessLabel = computed(() => {
  if (!agent.value || agent.value.kind !== 'harness') return t('views.AgentsListView.inline_llm')
  return currentVersion.value?.harness || agent.value.current_version_harness || t('common.not_available')
})
const usedByLabel = computed(() => {
  const count = agent.value?.used_by_count
  return count != null ? t('views.AgentDetailView.used_by_count', { count }) : t('common.not_available')
})

function safePreview(value: string): string {
  return value.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, '\uFFFD')
}
function kindLabel(value: string | null | undefined): string {
  return value === 'harness' ? t('views.AgentsListView.harness_kind') : t('views.AgentsListView.inline_llm')
}
function statusLabel(status: string): string {
  const key = `views.AgentVersionsView.status.${status}`
  return te(key) ? t(key) : status
}
async function load(): Promise<void> {
  loading.value = true
  error.value = null
  currentVersion.value = null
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
