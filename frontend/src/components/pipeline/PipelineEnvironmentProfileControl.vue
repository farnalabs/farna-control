<template>
  <div
    v-if="showEnvironmentProfileControl"
    class="flex items-center gap-1"
    v-tooltip.bottom="$t('views.PipelineEditorView.environment_profile_hint')"
  >
    <label
      for="pipeline-environment-profile"
      class="whitespace-nowrap text-[10px] text-muted-foreground"
      :title="$t('views.PipelineEditorView.environment_profile_hint')"
    >{{ $t('views.PipelineEditorView.environment_profile_label') }}:</label>
    <AppSelect
      id="pipeline-environment-profile"
      :model-value="environmentProfileInput"
      class="w-56"
      size="small"
      :options="environmentProfileSelectOptions"
      option-label="label"
      option-value="value"
      :title="$t('views.PipelineEditorView.environment_profile_hint')"
      :label="$t('views.PipelineEditorView.environment_profile_label')"
      :pt="{ label: { 'aria-describedby': 'pipeline-environment-profile-help' } }"
      :disabled="!canUpdatePipeline"
      @update:model-value="updateEnvironmentProfile"
      data-testid="pipeline-editor-environment-profile"
    >
      <template #option="{ option }">
        <span :data-value="option.value">{{ option.label }}</span>
      </template>
    </AppSelect>
    <span id="pipeline-environment-profile-help" class="sr-only">{{ $t('views.PipelineEditorView.environment_profile_hint') }}</span>
    <span
      v-if="environmentProfileError"
      role="alert"
      class="max-w-56 truncate text-xs text-destructive"
      :title="environmentProfileError"
      data-testid="pipeline-editor-environment-profile-error"
    >{{ environmentProfileError }}</span>
    <output
      v-else-if="environmentProfileStatus"
      class="max-w-56 truncate text-[10px] text-muted-foreground"
      data-testid="pipeline-editor-environment-profile-status"
    >{{ environmentProfileStatus }}</output>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { withTimeout } from '../../lib/requestTimeout'
import { runnerTierLabelKeyForProvider } from '../../lib/runnerTiers'
import { usePlanStore } from '../../stores/planStore'
import { useEnvironmentProfilesStore } from '../../stores/environmentProfiles'

interface Props {
  pipelineId: string
  pipeline: { environment_profile_id?: string | null } | null | undefined
  canUpdatePipeline: boolean
}

const props = defineProps<Props>()
const emit = defineEmits<{
  (e: 'bound', value: string | null): void
}>()

const { t } = useI18n()
const planStore = usePlanStore()
const environmentProfilesStore = useEnvironmentProfilesStore()

const environmentProfileInput = ref('')
const environmentProfileUpdateError = ref<string | null>(null)
const environmentProfileStatus = ref<string | null>(null)

const showEnvironmentProfileControl = computed(() =>
  planStore.featureEnabled('environment_profiles'),
)

function profileOptionLabel(name: string, providerType?: string | null): string {
  const labelKey = runnerTierLabelKeyForProvider(providerType)
  return labelKey ? `${name} — ${t(labelKey)}` : name
}

const environmentProfileOptions = computed(() => {
  const rows = environmentProfilesStore.profiles.map((profile) => ({
    id: profile.id,
    label: profileOptionLabel(profile.name, profile.provider_type),
  }))
  const bound = environmentProfileInput.value
  if (bound && !rows.some((row) => row.id === bound)) {
    rows.unshift({
      id: bound,
      label: t('views.PipelineEditorView.environment_profile_unavailable'),
    })
  }
  return rows
})

const environmentProfileSelectOptions = computed(() => [
  { value: '', label: t('views.PipelineEditorView.environment_profile_none') },
  ...environmentProfileOptions.value.map((row) => ({ value: row.id, label: row.label })),
])

const environmentProfileError = computed(() => {
  if (environmentProfileUpdateError.value) return environmentProfileUpdateError.value
  const loadError = environmentProfilesStore.error
  if (showEnvironmentProfileControl.value && loadError && props.canUpdatePipeline) {
    return t('views.PipelineEditorView.environment_profile_load_failed', { error: loadError })
  }
  return null
})

function profileLabelForId(id: string): string {
  const profile = environmentProfilesStore.profiles.find((candidate) => candidate.id === id)
  return profile ? profileOptionLabel(profile.name, profile.provider_type) : id
}

function syncEnvironmentProfileFromPipeline() {
  const stored = props.pipeline?.environment_profile_id
  environmentProfileInput.value = stored ?? ''
}

watch(
  () => props.pipeline?.environment_profile_id,
  () => syncEnvironmentProfileFromPipeline(),
  { immediate: true },
)

async function updateEnvironmentProfile(selected: unknown): Promise<void> {
  if (!props.canUpdatePipeline) return
  const raw = typeof selected === 'string' ? selected : ''
  const val = raw === '' ? null : raw
  environmentProfileInput.value = raw
  environmentProfileUpdateError.value = null
  environmentProfileStatus.value = null
  try {
    const { error } = await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
      params: { path: { pipeline_id: props.pipelineId } },
      body: { environment_profile_id: val },
      signal,
    }))
    if (error) {
      environmentProfileUpdateError.value = t('views.PipelineEditorView.environment_profile_update_failed', {
        error: formatApiError(error),
      })
      syncEnvironmentProfileFromPipeline()
      return
    }
    emit('bound', val)
    environmentProfileStatus.value = val
      ? t('views.PipelineEditorView.environment_profile_bound', { label: profileLabelForId(val) })
      : t('views.PipelineEditorView.environment_profile_cleared')
  } catch (e: unknown) {
    environmentProfileUpdateError.value = t('views.PipelineEditorView.environment_profile_update_failed', {
      error: formatApiError(e),
    })
    syncEnvironmentProfileFromPipeline()
  }
}

defineExpose({ updateEnvironmentProfile })
</script>
