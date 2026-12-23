<template>
  <DataCard
    heading-level="h2"
    :title="$t('views.WorkspaceFoldersPanel.title')"
    :description="$t('views.WorkspaceFoldersPanel.description')"
    data-testid="runner-workspace-panel"
  >
    <div ref="panelRef">
    <p v-if="capability" class="mb-4 text-xs text-muted-foreground" data-testid="runner-workspace-capability">
      {{ capabilitySummary }}
    </p>

    <form class="flex flex-col gap-3 sm:flex-row sm:items-end" @submit.prevent="addFolder">
      <div class="flex-1">
        <label for="runner-workspace-path-input" class="mb-1 block text-xs font-medium text-muted-foreground">
          {{ $t('views.WorkspaceFoldersPanel.path_label') }}
        </label>
        <Input
          id="runner-workspace-path-input"
          v-model="pathInput"
          type="text"
          :placeholder="$t('views.WorkspaceFoldersPanel.path_placeholder')"
          data-testid="runner-workspace-path-input"
        />
      </div>
      <div class="sm:w-56">
        <label for="runner-workspace-name-input" class="mb-1 block text-xs font-medium text-muted-foreground">
          {{ $t('views.WorkspaceFoldersPanel.name_label') }}
        </label>
        <Input
          id="runner-workspace-name-input"
          v-model="nameInput"
          type="text"
          :placeholder="$t('views.WorkspaceFoldersPanel.name_placeholder')"
          data-testid="runner-workspace-name-input"
        />
      </div>
      <div class="flex flex-col pb-2">
        <Checkbox
          v-model="readOnlyInput"
          :disabled="!readOnlySupported"
          :label="$t('views.WorkspaceFoldersPanel.read_only_label')"
          :aria-describedby="readOnlyHint ? 'runner-workspace-readonly-hint' : undefined"
          class="flex items-center gap-2 text-xs text-muted-foreground"
          data-testid="runner-workspace-readonly-input"
        />
        <p
          v-if="readOnlyHint"
          id="runner-workspace-readonly-hint"
          class="mt-1 text-xs text-muted-foreground"
          data-testid="runner-workspace-readonly-hint"
        >
          {{ readOnlyHint }}
        </p>
      </div>
      <Button
        type="button"
        :loading="adding"
        data-testid="runner-workspace-add"
        @click="addFolder"
      >
        {{ adding ? $t('views.WorkspaceFoldersPanel.adding') : $t('views.WorkspaceFoldersPanel.add') }}
      </Button>
    </form>

    <p
      v-if="actionError"
      class="mt-3 text-xs text-destructive-text"
      role="alert"
      aria-live="assertive"
      data-testid="runner-workspace-error"
    >
      {{ actionError }}
    </p>
    <p
      v-if="statusMessage"
      class="mt-3 text-xs text-success-text"
      aria-live="polite"
      data-testid="runner-workspace-status"
    >
      {{ statusMessage }}
    </p>

    <div
      v-if="loading"
      class="mt-4 flex items-center gap-2 text-xs text-muted-foreground"
      aria-live="polite"
      data-testid="runner-workspace-loading"
    >
      <LoadingSpinner size="sm" :padded="false" />
      <span>{{ $t('views.WorkspaceFoldersPanel.loading') }}</span>
    </div>
    <ErrorAlert
      v-else-if="loadError"
      class="mt-4"
      :message="loadError"
      :on-retry="loadFolders"
      data-testid="runner-workspace-load-error"
    />
    <ul v-else-if="folders.length" class="mt-4 space-y-2">
      <li
        v-for="folder in folders"
        :key="folder.id"
        :data-folder-id="folder.id"
        class="flex flex-wrap items-center gap-2 rounded-lg border border-input bg-muted/30 p-3 text-xs"
        data-testid="runner-workspace-row"
      >
        <span class="font-medium">{{ folder.name }}</span>
        <code class="break-all text-muted-foreground" data-testid="runner-workspace-path">{{ folder.path }}</code>
        <span
          v-if="folder.is_default"
          class="rounded-full bg-primary/10 px-2 py-0.5 text-primary-text"
          data-testid="runner-workspace-default-badge"
        >
          {{ $t('views.WorkspaceFoldersPanel.default_badge') }}
        </span>
        <span v-if="folder.read_only" class="rounded-full bg-muted px-2 py-0.5 text-muted-foreground">
          {{ $t('views.WorkspaceFoldersPanel.read_only_badge') }}
        </span>
        <div v-if="confirmingId === folder.id" class="ml-auto flex flex-wrap items-center gap-2">
          <span class="text-destructive-text">
            {{ $t('views.WorkspaceFoldersPanel.remove_confirm', { name: folder.name }) }}
            {{ $t('views.WorkspaceFoldersPanel.remove_confirm_hint') }}
          </span>
          <Button
            variant="danger"
            size="sm"
            :loading="removingId === folder.id"
            data-testid="runner-workspace-remove-confirm"
            @click="removeFolder(folder)"
          >
            {{ removingId === folder.id ? $t('views.WorkspaceFoldersPanel.removing') : $t('views.WorkspaceFoldersPanel.remove_confirm_action') }}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            data-testid="runner-workspace-remove-cancel"
            @click="cancelRemove"
          >
            {{ $t('views.WorkspaceFoldersPanel.cancel') }}
          </Button>
        </div>
        <Button
          v-else
          variant="danger-text"
          size="sm"
          class="ml-auto"
          :aria-label="$t('views.WorkspaceFoldersPanel.remove_aria', { path: folder.path })"
          data-testid="runner-workspace-remove"
          @click="requestRemove(folder)"
        >
          {{ $t('views.WorkspaceFoldersPanel.remove') }}
        </Button>
      </li>
    </ul>
    <div v-else data-testid="runner-workspace-empty">
      <EmptyState
        variant="bare"
        :title="$t('views.WorkspaceFoldersPanel.empty')"
        :description="$t('views.WorkspaceFoldersPanel.empty_hint')"
      />
    </div>
    </div>
  </DataCard>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import DataCard from '../ui/DataCard.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import LoadingSpinner from '../shared/LoadingSpinner.vue'
import Input from '../ui/Input.vue'
import Checkbox from '../ui/Checkbox.vue'
import Button from '../ui/Button.vue'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'

interface WorkspaceFolder {
  id: string
  name: string
  path: string
  read_only: boolean
  is_default: boolean
  created_at?: string | null
}

interface WorkspaceCapability {
  local_runner_available: boolean
  local_runner_state: string
  default_workspace_exists: boolean
  allowlist_enforced: boolean
  local_supports_read_only: boolean
  docker_supports_read_only: boolean
  docker_engine_configured: boolean
  workspace_selection_field: string
}

const { t } = useI18n()

const folders = ref<WorkspaceFolder[]>([])
const capability = ref<WorkspaceCapability | null>(null)
const loading = ref(false)
const loadError = ref<string | null>(null)
const actionError = ref<string | null>(null)
const statusMessage = ref<string | null>(null)
const adding = ref(false)
const removingId = ref<string | null>(null)
const confirmingId = ref<string | null>(null)

const pathInput = ref('')
const nameInput = ref('')
const readOnlyInput = ref(false)
const panelRef = ref<HTMLElement | null>(null)

const readOnlySupported = computed(() => {
  const cap = capability.value
  if (!cap) return false
  return Boolean((cap.docker_engine_configured && cap.docker_supports_read_only) || cap.local_supports_read_only)
})

const readOnlyHint = computed(() => {
  const cap = capability.value
  if (!cap) return t('views.WorkspaceFoldersPanel.read_only_checking')
  if (readOnlySupported.value) return ''
  if (!cap.docker_engine_configured) return t('views.WorkspaceFoldersPanel.read_only_unavailable')
  return t('views.WorkspaceFoldersPanel.read_only_unsupported')
})

const defaultFolder = computed(() => folders.value.find((folder) => folder.is_default) ?? null)

const localRunnerLabel = computed(() => {
  const cap = capability.value
  if (!cap) return ''
  if (cap.local_runner_available) return t('views.WorkspaceFoldersPanel.local_ready')
  const keyByState: Record<string, string> = {
    executor_missing: 'views.WorkspaceFoldersPanel.local_executor_missing',
    executor_unusable: 'views.WorkspaceFoldersPanel.local_executor_unusable',
  }
  const key = keyByState[cap.local_runner_state]
  return key ? t(key) : t('views.WorkspaceFoldersPanel.local_unavailable')
})

const dockerRunnerLabel = computed(() => {
  const cap = capability.value
  if (!cap) return ''
  return cap.docker_engine_configured
    ? t('views.WorkspaceFoldersPanel.docker_ready')
    : t('views.WorkspaceFoldersPanel.docker_not_configured')
})

const defaultWorkspaceLabel = computed(() => {
  const cap = capability.value
  if (!cap) return ''
  if (defaultFolder.value) {
    if (!cap.default_workspace_exists) {
      return t('views.WorkspaceFoldersPanel.default_allowlisted_missing', { name: defaultFolder.value.name })
    }
    return t('views.WorkspaceFoldersPanel.default_allowlisted', { name: defaultFolder.value.name })
  }
  return cap.default_workspace_exists
    ? t('views.WorkspaceFoldersPanel.default_not_allowlisted')
    : t('views.WorkspaceFoldersPanel.default_missing')
})

const capabilitySummary = computed(() =>
  t('views.WorkspaceFoldersPanel.capability_summary', {
    local: localRunnerLabel.value,
    docker: dockerRunnerLabel.value,
    default_workspace: defaultWorkspaceLabel.value,
  }),
)

watch(readOnlySupported, (supported) => {
  if (!supported) readOnlyInput.value = false
})

async function loadFolders() {
  loading.value = true
  loadError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/runners/workspaces')
    if (error) {
      loadError.value = formatApiError(error)
      return
    }
    const payload = data as { folders?: WorkspaceFolder[]; capability?: WorkspaceCapability } | undefined
    folders.value = payload?.folders ?? []
    capability.value = payload?.capability ?? null
  } catch (err) {
    loadError.value = formatApiError(err)
  } finally {
    loading.value = false
  }
}

async function addFolder() {
  actionError.value = null
  statusMessage.value = null
  const path = pathInput.value.trim()
  if (!path) {
    actionError.value = t('views.WorkspaceFoldersPanel.path_required')
    return
  }
  adding.value = true
  try {
    const { error } = await api.POST('/api/v1/runners/workspaces', {
      body: {
        path,
        name: nameInput.value.trim() || null,
        read_only: readOnlySupported.value && readOnlyInput.value,
      },
    })
    if (error) {
      actionError.value = formatApiError(error)
      return
    }
    pathInput.value = ''
    nameInput.value = ''
    readOnlyInput.value = false
    statusMessage.value = t('views.WorkspaceFoldersPanel.added')
    await loadFolders()
  } catch (err) {
    actionError.value = formatApiError(err)
  } finally {
    adding.value = false
  }
}

function focusSelector(selector: string) {
  const element = panelRef.value?.querySelector<HTMLElement>(selector)
  element?.focus()
}

async function focusConfirmButton() {
  await nextTick()
  focusSelector('[data-testid="runner-workspace-remove-confirm"]')
}

async function focusRemoveButton(folderId: string) {
  await nextTick()
  focusSelector(`[data-folder-id="${folderId}"] [data-testid="runner-workspace-remove"]`)
}

async function focusAfterRemoval() {
  await nextTick()
  const remainingRemove = panelRef.value?.querySelector<HTMLElement>('[data-testid="runner-workspace-remove"]')
  if (remainingRemove) {
    remainingRemove.focus()
    return
  }
  focusSelector('#runner-workspace-path-input')
}

function requestRemove(folder: WorkspaceFolder) {
  actionError.value = null
  statusMessage.value = null
  confirmingId.value = folder.id
  void focusConfirmButton()
}

async function cancelRemove() {
  const folderId = confirmingId.value
  confirmingId.value = null
  if (folderId) await focusRemoveButton(folderId)
}

async function removeFolder(folder: WorkspaceFolder) {
  actionError.value = null
  statusMessage.value = null
  removingId.value = folder.id
  try {
    const { error } = await api.DELETE('/api/v1/runners/workspaces/{folder_id}', {
      params: { path: { folder_id: folder.id } },
    })
    if (error) {
      actionError.value = formatApiError(error)
      return
    }
    confirmingId.value = null
    statusMessage.value = t('views.WorkspaceFoldersPanel.removed', { path: folder.path })
    await loadFolders()
    await focusAfterRemoval()
  } catch (err) {
    actionError.value = formatApiError(err)
  } finally {
    removingId.value = null
  }
}

onMounted(loadFolders)
</script>
