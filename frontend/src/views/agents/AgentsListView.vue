<template>
  <div class="page-wide py-8">
    <AgentsPageHeader />
    <div class="mt-6 space-y-4">
      <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <Input
          v-model="search"
          type="search"
          :aria-label="$t('views.AgentsListView.search')"
          :placeholder="$t('views.AgentsListView.search_placeholder')"
          data-testid="agents-list-search"
          class="w-full sm:max-w-sm"
        />
        <div class="flex flex-wrap gap-2">
          <AppSelect
            v-model="kind"
            :aria-label="$t('views.AgentsListView.filter_kind')"
            :options="kindOptions"
            option-label="label"
            option-value="value"
            data-testid="agents-list-kind-filter"
          />
          <Button v-if="canCreate" data-testid="agents-list-new" @click="newAgent('blank')">{{ $t('views.AgentsListView.new_agent') }}</Button>
        </div>
      </div>
      <Notice v-if="permissionsReady && !canCreate" variant="info" data-testid="agents-list-read-only">
        {{ $t('views.AgentsListView.read_only') }}
      </Notice>

      <div v-if="loading" data-testid="agents-list-loading" aria-live="polite"><LoadingSpinner /></div>
      <ErrorAlert v-else-if="error" :message="error" :on-retry="load" data-testid="agents-list-error" />
      <EmptyState
        v-else-if="filteredAgents.length === 0"
        data-testid="agents-list-empty"
        :title="hasFilters ? $t('views.AgentsListView.no_matches') : $t('views.AgentsListView.empty_title')"
        :description="hasFilters ? $t('views.AgentsListView.no_matches_description') : $t('views.AgentsListView.empty_description')"
      >
        <div class="flex flex-wrap justify-center gap-2">
          <Button v-if="canCreate && !hasFilters" data-testid="agents-list-start-blank" @click="newAgent('blank')">{{ $t('views.AgentsListView.start_from_blank') }}</Button>
          <Button v-if="canCreate && !hasFilters" variant="secondary" data-testid="agents-list-start-existing" @click="newAgent('existing')">{{ $t('views.AgentsListView.start_from_existing') }}</Button>
          <Button v-if="hasFilters" variant="secondary" data-testid="agents-list-clear-filters" @click="clearFilters">{{ $t('views.AgentsListView.clear_filters') }}</Button>
        </div>
      </EmptyState>
      <div v-else class="table-wrapper" data-testid="agents-list-table-wrap">
        <table class="w-full text-left text-sm">
          <thead><tr>
            <th class="table-header">{{ $t('views.AgentsListView.name') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.description') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.kind') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.harness') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.version') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.based_on') }}</th>
            <th class="table-header">{{ $t('views.AgentsListView.used_by') }}</th>
          </tr></thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="agent in filteredAgents"
              :key="agent.id"
              class="cursor-pointer hover:bg-muted/30"
              tabindex="0"
              :data-testid="`agents-list-row-${agent.id}`"
              @click="openAgent(agent.id)"
              @keydown.enter="openAgent(agent.id)"
              @keydown.space.prevent="openAgent(agent.id)"
            >
              <td class="table-cell font-medium">{{ agent.name }}</td>
              <td class="table-cell text-muted-foreground">{{ agent.description || $t('common.not_available') }}</td>
              <td class="table-cell"><span class="rounded bg-primary/10 px-2 py-0.5 text-xs">{{ kindLabel(agent.kind) }}</span></td>
              <td class="table-cell">{{ harness(agent) }}</td>
              <td class="table-cell font-mono text-xs">{{ version(agent) }}</td>
              <td class="table-cell text-muted-foreground">{{ basedOn(agent) }}</td>
              <td class="table-cell">{{ usedBy(agent) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import type { components } from '../../lib/api/client'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import AgentsPageHeader from '../../components/agents/AgentsPageHeader.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../../components/shared/LoadingSpinner.vue'
import Notice from '../../components/shared/Notice.vue'
import Button from '../../components/ui/Button.vue'
import Input from '../../components/ui/Input.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import { usePlanStore } from '../../stores/planStore'

type Agent = components['schemas']['AgentResponse']
const router = useRouter()
const { t } = useI18n()
const planStore = usePlanStore()
void planStore.fetchPermissions()
const agents = ref<Agent[]>([])
const search = ref('')
const kind = ref('all')
const loading = ref(true)
const error = ref<string | null>(null)
const permissionsReady = computed(() => planStore.permissionsSource !== 'none')
const canCreate = computed(() => planStore.userPermissions.includes('agent.create'))
const kindOptions = computed(() => [
  { value: 'all', label: t('views.AgentsListView.all_kinds') },
  { value: 'harness', label: t('views.AgentsListView.harness_kind') },
  { value: 'inline_llm', label: t('views.AgentsListView.inline_llm') },
])
const hasFilters = computed(() => search.value.trim().length > 0 || kind.value !== 'all')
const filteredAgents = computed(() => agents.value.filter((agent) => {
  const query = search.value.trim().toLowerCase()
  const matchesText = !query || [agent.name, agent.description ?? '', agent.kind, agent.slug ?? ''].some((value) => value.toLowerCase().includes(query))
  return matchesText && (kind.value === 'all' || agent.kind === kind.value)
}))

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const response = await api.GET('/api/v1/agents', { params: { query: { page: 1, page_size: 100 } } })
    if (response.error) throw new Error(formatApiError(response.error))
    agents.value = response.data?.items ?? []
  } catch (err) {
    error.value = formatApiError(err)
  } finally { loading.value = false }
}
function clearFilters(): void { search.value = ''; kind.value = 'all' }
function newAgent(startFrom: 'blank' | 'existing'): void {
  void router.push({ name: 'agent-create', query: { start_from: startFrom } })
}
function openAgent(id: string): void { void router.push({ name: 'agent-detail', params: { id } }) }
function kindLabel(value: string | null | undefined): string {
  if (value === 'harness') return t('views.AgentsListView.harness_kind')
  return t('views.AgentsListView.inline_llm')
}
function version(agent: Agent): string {
  return agent.current_version_no != null
    ? t('views.AgentsListView.version_number', { version: agent.current_version_no })
    : t('views.AgentsListView.no_published_version')
}
function harness(agent: Agent): string {
  if (agent.kind !== 'harness') return t('views.AgentsListView.inline_llm')
  return agent.current_version_harness || t('common.not_available')
}
function basedOn(agent: Agent): string {
  return agent.current_version_parent_no != null
    ? t('views.AgentsListView.version_number', { version: agent.current_version_parent_no })
    : t('common.not_available')
}
function usedBy(agent: Agent): string {
  return agent.used_by_count != null
    ? t('views.AgentsListView.used_by_count', { count: agent.used_by_count })
    : t('common.not_available')
}
void load()
</script>
