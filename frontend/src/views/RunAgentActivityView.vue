<template>
  <div class="page-wide space-y-6">
    <PageHeader
      :title="$t('views.RunAgentActivityView.title')"
      :subtitle="$t('views.RunAgentActivityView.subtitle')"
      data-testid="agent-activity-title"
    >
      <template #right>
        <router-link
          :to="`/runs/${runId}`"
          data-testid="agent-activity-back-to-run"
          class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-sm font-medium text-primary-text hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {{ $t('views.RunAgentActivityView.back_to_run') }}
        </router-link>
      </template>
    </PageHeader>

    <output
      aria-live="polite"
      data-testid="agent-activity-loading"
      class="sr-only"
    >{{ loading ? $t('views.RunAgentActivityView.loading') : '' }}</output>

    <div
      v-if="loading"
      aria-hidden="true"
      class="flex items-center gap-3 text-sm text-muted-foreground"
    >
      <LoadingSpinner :padded="false" size="sm" />
      <span>{{ $t('views.RunAgentActivityView.loading') }}</span>
    </div>

    <ErrorAlert
      v-else-if="error"
      data-testid="agent-activity-error"
      :message="error"
      :on-retry="load"
      retry-test-id="agent-activity-retry"
    />

    <template v-else-if="activity">
      <Notice
        v-if="activity.capture_degraded"
        variant="warning"
        data-testid="agent-activity-capture-degraded"
        :title="$t('views.RunAgentActivityView.capture_degraded_title')"
        :message="$t('views.RunAgentActivityView.capture_degraded_note')"
      >
        <p
          v-if="degradedClasses"
          data-testid="agent-activity-capture-degraded-classes"
          class="mt-1 text-xs"
        >
          {{ $t('views.RunAgentActivityView.capture_degraded_classes', { classes: degradedClasses }) }}
        </p>
      </Notice>

      <DataCard
        data-testid="agent-activity-scope"
        variant="bordered"
        padding="md"
        :title="$t('views.RunAgentActivityView.scope_label')"
      >
        <p data-testid="agent-activity-scope-note" class="text-sm text-muted-foreground">
          {{ activity.scope_note || $t('views.RunAgentActivityView.scope_note') }}
        </p>
      </DataCard>

      <EmptyState
        v-if="!hasAnyActivity"
        data-testid="agent-activity-empty"
        variant="bare"
        :title="$t('views.RunAgentActivityView.empty')"
      />

      <template v-else>
        <DataCard
          v-for="section in sections"
          :key="section.key"
          data-testid="agent-activity-section"
          :title="section.title"
          heading-level="h2"
          padding="lg"
          elevation="sm"
          class="space-y-3"
        >
          <p
            v-if="section.records.length === 0"
            data-testid="agent-activity-section-empty"
            class="text-sm text-muted-foreground"
          >
            {{ $t('views.RunAgentActivityView.section_empty') }}
          </p>
          <AgentActivityRecord
            v-for="(record, index) in section.records"
            :key="`${section.key}-${index}`"
            :record="record"
            :index="index"
          />
        </DataCard>

        <DataCard
          data-testid="agent-activity-capability-deltas"
          :title="$t('views.RunAgentActivityView.section_capability_deltas')"
          heading-level="h2"
          padding="lg"
          elevation="sm"
          class="space-y-3"
        >
          <p
            v-if="activity.capability_deltas_unavailable"
            data-testid="agent-activity-capability-deltas-unavailable"
            class="text-sm text-warning-text"
          >
            {{ $t('views.RunAgentActivityView.capability_deltas_unavailable') }}
          </p>
          <p
            v-else-if="capabilityDeltas.length === 0"
            data-testid="agent-activity-capability-deltas-empty"
            class="text-sm text-muted-foreground"
          >
            {{ $t('views.RunAgentActivityView.capability_deltas_empty') }}
          </p>
          <div v-else class="space-y-3">
            <CapabilityDeltaRow
              v-for="(delta, index) in capabilityDeltas"
              :key="capabilityDeltaKey(delta, index)"
              :delta="delta"
              row-testid="agent-activity-capability-delta-row"
            />
          </div>
        </DataCard>
      </template>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import DataCard from '@/components/ui/DataCard.vue'
import LoadingSpinner from '@/components/shared/LoadingSpinner.vue'
import PageHeader from '@/components/shared/PageHeader.vue'
import EmptyState from '@/components/shared/EmptyState.vue'
import ErrorAlert from '@/components/shared/ErrorAlert.vue'
import Notice from '@/components/shared/Notice.vue'
import AgentActivityRecord from '@/components/runs/AgentActivityRecord.vue'
import CapabilityDeltaRow from '@/components/runs/CapabilityDeltaRow.vue'
import { capabilityDeltaKey, type CapabilityDelta } from '@/components/runs/capabilityDeltas'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'

type AgentActivityResponse = components['schemas']['AgentActivityResponse']
type AgentActivityCaptureRecord = components['schemas']['AgentActivityCaptureRecord']
type SectionKey =
  | 'configuration_snapshots'
  | 'governance_events'
  | 'tool_calls'
  | 'model_calls'
  | 'approvals'
  | 'policy_decisions'

interface SectionDefinition {
  key: SectionKey
  titleKey: string
}

const sectionDefinitions: SectionDefinition[] = [
  { key: 'configuration_snapshots', titleKey: 'views.RunAgentActivityView.section_configuration_snapshots' },
  { key: 'governance_events', titleKey: 'views.RunAgentActivityView.section_governance_events' },
  { key: 'tool_calls', titleKey: 'views.RunAgentActivityView.section_tool_calls' },
  { key: 'model_calls', titleKey: 'views.RunAgentActivityView.section_model_calls' },
  { key: 'approvals', titleKey: 'views.RunAgentActivityView.section_approvals' },
  { key: 'policy_decisions', titleKey: 'views.RunAgentActivityView.section_policy_decisions' },
]

const route = useRoute()
const { t } = useI18n()

const activity = ref<AgentActivityResponse | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)

const runId = computed<string>(() => String(route.params.id ?? ''))
let requestId = 0

async function load(): Promise<void> {
  const current = ++requestId
  loading.value = true
  error.value = null
  if (!runId.value) {
    activity.value = null
    error.value = t('views.RunAgentActivityView.unavailable')
    loading.value = false
    return
  }
  try {
    const { data, error: apiError } = await api.GET('/api/v1/runs/{run_id}/agent-activity', {
      params: { path: { run_id: runId.value } },
    })
    if (current !== requestId) return
    if (apiError || !data) {
      activity.value = null
      error.value = t('views.RunAgentActivityView.unavailable')
      return
    }
    activity.value = data
  } catch {
    if (current !== requestId) return
    activity.value = null
    error.value = t('views.RunAgentActivityView.unavailable')
  } finally {
    if (current === requestId) loading.value = false
  }
}

onMounted(load)
watch(runId, load)

const sections = computed(() =>
  sectionDefinitions.map((section) => ({
    key: section.key,
    title: t(section.titleKey),
    records: ((activity.value?.[section.key] ?? []) as AgentActivityCaptureRecord[]),
  })),
)

const capabilityDeltas = computed<CapabilityDelta[]>(() => {
  const deltas = activity.value?.capability_deltas ?? []
  return deltas as CapabilityDelta[]
})

const degradedClasses = computed<string>(() => (activity.value?.degraded_capture_classes ?? []).join(', '))

const hasAnyActivity = computed<boolean>(
  () =>
    sections.value.some((section) => section.records.length > 0)
    || capabilityDeltas.value.length > 0
    || Boolean(activity.value?.capability_deltas_unavailable),
)
</script>
