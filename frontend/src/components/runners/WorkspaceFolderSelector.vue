<template>
  <fieldset class="space-y-2" data-testid="workspace-folder-selector">
    <legend :id="legendId" class="mb-1 block text-sm font-medium">
      {{ label || $t('components.WorkspaceFolderSelector.label') }}
    </legend>
    <p :id="helpId" class="text-xs text-muted-foreground">
      {{ help || $t('components.WorkspaceFolderSelector.help') }}
    </p>

    <div
      v-if="loading"
      class="flex items-center gap-2 py-2 text-xs text-muted-foreground"
      aria-live="polite"
      data-testid="workspace-folder-loading"
    >
      <LoadingSpinner size="sm" :padded="false" />
      <span>{{ $t('components.WorkspaceFolderSelector.loading') }}</span>
    </div>
    <ErrorAlert
      v-else-if="error !== null"
      :message="error || $t('components.WorkspaceFolderSelector.load_failed')"
      :on-retry="retry"
      retry-test-id="workspace-folder-retry"
      data-testid="workspace-folder-load-error"
    />

    <template v-else-if="loaded">
      <p
        v-if="issue === 'stale'"
        role="alert"
        class="text-xs text-destructive-text"
        data-testid="workspace-folder-stale-warning"
      >
        {{ $t('components.WorkspaceFolderSelector.stale_warning') }}
      </p>
      <p
        v-else-if="issue === 'missing_on_disk'"
        role="alert"
        class="text-xs text-destructive-text"
        data-testid="workspace-folder-missing-warning"
      >
        {{ $t('components.WorkspaceFolderSelector.missing_warning') }}
      </p>
      <p
        v-else-if="issue === 'read_only_unsupported'"
        role="alert"
        class="text-xs text-destructive-text"
        data-testid="workspace-folder-readonly-warning"
      >
        {{ $t('components.WorkspaceFolderSelector.read_only_selected_warning', { provider: providerLabel }) }}
      </p>

      <p
        v-if="showReadOnlyNote"
        role="note"
        class="text-xs text-muted-foreground"
        data-testid="workspace-folder-readonly-note"
      >
        {{ $t('components.WorkspaceFolderSelector.read_only_note', { provider: providerLabel }) }}
      </p>

      <EmptyState
        v-if="folders.length === 0 && !staleSelection"
        variant="bare"
        :title="$t('components.WorkspaceFolderSelector.empty_title')"
        :description="emptyDescription || $t('components.WorkspaceFolderSelector.empty_description')"
        data-testid="workspace-folder-empty"
      />

      <RadioGroup
        :model-value="selectedId"
        :options="options"
        :name="radioName"
        :aria-labelledby="legendId"
        :aria-describedby="helpId"
        class="space-y-2"
        option-class="flex min-h-11 cursor-pointer flex-col gap-1 rounded-lg border border-border bg-muted/20 px-3 py-2 text-sm transition-colors focus-within:ring-2 focus-within:ring-ring motion-reduce:transition-none"
        selected-class="border-primary bg-primary/5 ring-1 ring-primary"
        control-class="mr-2 accent-primary"
        label-class="font-medium"
        description-class="text-xs text-muted-foreground"
        badge-class="ml-2 inline-block rounded-full bg-primary/10 px-2 py-0.5 text-xs font-medium text-primary-text"
        data-testid="workspace-folder-options"
        @update:model-value="onSelect"
      />

      <output
        v-if="selectedSummary"
        class="block text-xs text-muted-foreground"
        aria-live="polite"
        data-testid="workspace-folder-selected"
      >
        {{ selectedSummary }}
      </output>
    </template>

    <p
      v-if="issue === 'unverified'"
      role="alert"
      class="text-xs text-destructive-text"
      data-testid="workspace-folder-unverified-warning"
    >
      {{ $t('components.WorkspaceFolderSelector.unverified_warning') }}
    </p>
  </fieldset>
</template>

<script setup lang="ts">
/*
 * Reusable allowlisted-host-workspace-folder selector.
 *
 * Reusable contract (shared with the future onboarding local-filesystem source
 * step; see docs/product-map/auth/onboarding.md):
 * - Drive it with `useWorkspaceCapability()` from
 *   `composables/workspaceFolderSelection.ts` and pass `capability`, `loading`,
 *   `loaded` and `error` here.
 * - Pass `modelValue` (the selected folder id or null) and `providerType`.
 *   Optional `label`, `help`, `emptyDescription` and `allowNone` let a
 *   non-profile surface (the onboarding source step) supply its own copy and
 *   require a folder choice without forking the control.
 * - Listen for `update:modelValue` (folder id, or null for no folder) and
 *   `retry` (re-runs the capability load).
 * - `supportsWorkspaceSelection(providerType)` gates whether the control may
 *   be offered; `workspaceSelectionIssue()` mirrors the backend save-time
 *   validation for the caller's submit guard.
 *
 * The control is rendered only for providers that support host workspace
 * selection (local and runner_docker). It never displays host paths: the
 * capability endpoint returns path-free folder summaries only.
 */
import { computed, useId } from 'vue'
import { useI18n } from 'vue-i18n'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import LoadingSpinner from '../shared/LoadingSpinner.vue'
import {
  normalizeProviderType,
  providerSupportsReadOnly,
  workspaceSelectionIssue,
  type WorkspaceCapability,
} from '../../composables/workspaceFolderSelection'

const props = withDefaults(defineProps<{
  modelValue: string | null
  providerType: string
  capability: WorkspaceCapability | null
  loading?: boolean
  loaded?: boolean
  error?: string | null
  /** Optional label override for surfaces whose context is not a profile form. */
  label?: string | null
  /** Optional help copy override for surfaces whose context is not a profile form. */
  help?: string | null
  /** Optional empty-state description override. */
  emptyDescription?: string | null
  /** Whether the "no host folder" choice is offered (profiles allow it; a local source requires a folder). */
  allowNone?: boolean
}>(), {
  loading: false,
  loaded: false,
  error: null,
  label: null,
  help: null,
  emptyDescription: null,
  allowNone: true,
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: string | null): void
  (e: 'retry'): void
}>()

const { t } = useI18n()
const legendId = useId()
const helpId = useId()
const radioName = useId()

const folders = computed(() => props.capability?.folders ?? [])
const selectedId = computed(() => (props.modelValue ?? '').trim())
const provider = computed(() => normalizeProviderType(props.providerType))
const providerLabel = computed(() => (
  provider.value === 'local'
    ? t('components.WorkspaceFolderSelector.provider_local')
    : t('components.WorkspaceFolderSelector.provider_runner_docker')
))
const readOnlySupported = computed(() => providerSupportsReadOnly(props.capability, props.providerType))
const issue = computed(() => workspaceSelectionIssue(props.providerType, props.modelValue, {
  capability: props.capability,
  loaded: props.loaded,
  loading: props.loading,
  error: props.error,
}))
const selectedFolder = computed(() => folders.value.find((folder) => folder.id === selectedId.value) ?? null)
const staleSelection = computed(() => selectedId.value !== '' && !selectedFolder.value)
const showReadOnlyNote = computed(() => (
  !readOnlySupported.value && folders.value.some((folder) => folder.read_only)
))

const options = computed<RadioOption<string>[]>(() => {
  const list: RadioOption<string>[] = []
  if (props.allowNone) {
    list.push({
      value: '',
      label: t('components.WorkspaceFolderSelector.none_label'),
      description: t('components.WorkspaceFolderSelector.none_description'),
      testid: 'workspace-folder-option-none',
    })
  }
  if (staleSelection.value) {
    list.unshift({
      value: selectedId.value,
      label: t('components.WorkspaceFolderSelector.stale_option_label'),
      description: t('components.WorkspaceFolderSelector.stale_option_description', { id: selectedId.value }),
      badge: t('components.WorkspaceFolderSelector.stale_badge'),
      disabled: true,
      testid: 'workspace-folder-option-stale',
    })
  }
  for (const folder of folders.value) {
    const missing = folder.exists_on_disk !== true
    const readOnlyBlocked = folder.read_only && !readOnlySupported.value
    const badges: string[] = []
    if (folder.is_default) badges.push(t('components.WorkspaceFolderSelector.default_badge'))
    if (folder.read_only) badges.push(t('components.WorkspaceFolderSelector.read_only_badge'))
    let description = ''
    if (missing) {
      description = t('components.WorkspaceFolderSelector.folder_missing_description')
    } else if (readOnlyBlocked) {
      description = t('components.WorkspaceFolderSelector.folder_read_only_unsupported_description', { provider: providerLabel.value })
    } else if (folder.read_only) {
      description = t('components.WorkspaceFolderSelector.folder_read_only_description')
    }
    list.push({
      value: folder.id,
      label: folder.name,
      badge: badges.join(' · '),
      description,
      disabled: missing || readOnlyBlocked,
      testid: 'workspace-folder-option',
    })
  }
  return list
})

const selectedSummary = computed(() => {
  const folder = selectedFolder.value
  if (!folder) return ''
  return t('components.WorkspaceFolderSelector.selected_summary', {
    name: folder.name,
    scope: folder.is_default
      ? t('components.WorkspaceFolderSelector.default_badge')
      : t('components.WorkspaceFolderSelector.custom_badge'),
    access: folder.read_only
      ? t('components.WorkspaceFolderSelector.read_only_badge')
      : t('components.WorkspaceFolderSelector.read_write_badge'),
  })
})

function onSelect(value: string | number) {
  emit('update:modelValue', value === '' ? null : String(value))
}

function retry() {
  emit('retry')
}
</script>
