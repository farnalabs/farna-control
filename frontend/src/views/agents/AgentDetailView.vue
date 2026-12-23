<template>
  <div class="page-wide py-8">
    <BackLink to="/agents" :label="$t('views.AgentDetailView.back_to_agents')" class="mb-2" data-testid="agent-detail-back-link" />
    <div v-if="loading" data-testid="agent-detail-loading" aria-live="polite"><LoadingSpinner /></div>
    <ErrorAlert v-else-if="error" :message="error" :on-retry="load" data-testid="agent-detail-error" />
    <template v-else-if="agent">
      <PageHeader :title="agent.name" :subtitle="agent.description || $t('views.AgentDetailView.subtitle')">
        <template #right>
          <div class="flex flex-wrap gap-2">
            <Button data-testid="agent-detail-versions" variant="secondary" @click="openVersions">{{ $t('views.AgentDetailView.version_history') }}</Button>
            <Button v-if="canUpdate" data-testid="agent-detail-edit" @click="editAgent">{{ $t('views.AgentDetailView.edit') }}</Button>
          </div>
        </template>
      </PageHeader>
      <div class="mt-6 grid gap-4 md:grid-cols-2">
        <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-detail-summary">
          <h2 class="font-semibold">{{ $t('views.AgentDetailView.summary') }}</h2>
          <dl class="mt-3 space-y-2 text-sm"><div><dt class="text-muted-foreground">{{ $t('views.AgentDetailView.kind') }}</dt><dd>{{ agent.kind }}</dd></div><div><dt class="text-muted-foreground">{{ $t('views.AgentDetailView.current_version') }}</dt><dd class="font-mono text-xs">{{ agent.current_version_id || $t('views.AgentDetailView.draft') }}</dd></div><div><dt class="text-muted-foreground">{{ $t('views.AgentDetailView.harness') }}</dt><dd>{{ agent.kind === 'external' ? $t('views.AgentsListView.external') : $t('views.AgentsListView.default_harness') }}</dd></div></dl>
        </section>
        <section class="rounded-lg border border-border bg-card p-4" data-testid="agent-detail-preview">
          <h2 class="font-semibold">{{ $t('views.AgentDetailView.preview') }}</h2>
          <pre class="mt-3 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{{ safePreview(agent.prompt_template) }}</pre>
        </section>
      </div>
    </template>
  </div>
</template>
<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { components } from '../../lib/api/client'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import BackLink from '../../components/BackLink.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../../components/shared/LoadingSpinner.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
import Button from '../../components/ui/Button.vue'
type Agent = components['schemas']['AgentResponse']
const route = useRoute(); const router = useRouter(); const agent = ref<Agent | null>(null); const loading = ref(true); const error = ref<string | null>(null); const canUpdate = true
function safePreview(value: string): string { return value.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, '�') }
async function load(): Promise<void> { loading.value = true; error.value = null; try { const response = await api.GET('/api/v1/agents/{agent_id}', { params: { path: { agent_id: String(route.params.id) } } }); if (response.error) throw new Error(formatApiError(response.error)); agent.value = response.data ?? null } catch (err) { error.value = formatApiError(err) } finally { loading.value = false } }
function editAgent(): void { void router.push({ name: 'agent-edit', params: { id: route.params.id } }) }
function openVersions(): void { void router.push({ name: 'agent-versions', params: { id: route.params.id } }) }
void load()
</script>
