<template>
  <section class="space-y-3" data-testid="first-run-wizard-source-local">
    <p
      class="rounded-lg border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground"
      data-testid="first-run-wizard-source-local-meaning"
    >
      {{ $t('components.onboarding.OnboardingSourceStep.local.meaning') }}
    </p>

    <div data-testid="first-run-wizard-source-local-selector">
      <WorkspaceFolderSelector
        :model-value="selectedId"
        provider-type="local"
        :capability="capability"
        :loading="loading"
        :loaded="loaded"
        :error="error"
        :label="$t('components.onboarding.OnboardingSourceStep.local.label')"
        :help="$t('components.onboarding.OnboardingSourceStep.local.help')"
        :empty-description="$t('components.onboarding.OnboardingSourceStep.local.empty_description')"
        :allow-none="false"
        @update:model-value="selectedId = $event"
        @retry="retry"
      />
    </div>

    <p
      v-if="loaded && !selectedId"
      class="text-xs text-muted-foreground"
      aria-live="polite"
      data-testid="first-run-wizard-source-local-required"
    >
      {{ $t('components.onboarding.OnboardingSourceStep.local.required') }}
    </p>
  </section>
</template>

<script setup lang="ts">
/**
 * Local-workspace source option for the onboarding Source step.
 *
 * Delegates the allowlisted-folder contract to the shared workspace selector
 * (`WorkspaceFolderSelector.vue` + `useWorkspaceCapability()`), so the
 * capability endpoint, path-free folder summaries and the missing/stale/
 * read-only validation rules are never reimplemented. The meaning copy states
 * the host-machine reality honestly; no host path is ever requested or shown.
 */
import { computed, onMounted, ref, watch } from 'vue'
import WorkspaceFolderSelector from '../runners/WorkspaceFolderSelector.vue'
import {
  useWorkspaceCapability,
  workspaceSelectionIssue,
} from '../../composables/workspaceFolderSelection'
import type { OnboardingLocalSourceSelection } from '../../composables/onboardingSourceSelection'

const props = withDefaults(defineProps<{
  initialSelection?: OnboardingLocalSourceSelection | null
}>(), {
  initialSelection: null,
})

const emit = defineEmits<{
  (e: 'update:value', value: OnboardingLocalSourceSelection | null): void
}>()

const {
  capability,
  loading,
  loaded,
  error,
  load,
  ensureLoaded,
} = useWorkspaceCapability()

const selectedId = ref<string | null>(props.initialSelection?.workspaceFolderId ?? null)

const state = computed(() => ({
  capability: capability.value,
  loaded: loaded.value,
  loading: loading.value,
  error: error.value,
}))
const issue = computed(() => workspaceSelectionIssue('local', selectedId.value, state.value))
const selectedFolder = computed(() =>
  (capability.value?.folders ?? []).find(folder => folder.id === selectedId.value) ?? null,
)
const value = computed<OnboardingLocalSourceSelection | null>(() => {
  const folder = selectedFolder.value
  if (!folder || issue.value !== null) return null
  return {
    kind: 'local',
    workspaceFolderId: folder.id,
    readOnly: folder.read_only,
    folderName: folder.name,
  }
})

watch(value, next => emit('update:value', next), { immediate: true })

function retry(): void {
  void load()
}

onMounted(() => {
  void ensureLoaded()
})
</script>
