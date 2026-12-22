<template>
  <DataCard
    heading-level="h2"
    :title="$t('views.WorkspaceFoldersPanel.title')"
    :description="$t('views.WorkspaceFoldersPanel.description')"
    data-testid="runner-workspace-panel"
  >
    <p v-if="capability" class="mb-4 text-xs text-muted-foreground" data-testid="runner-workspace-capability">
      {{
        $t('views.WorkspaceFoldersPanel.capability_summary', {
          runner: capability.local_runner_state,
          path: capability.default_workspace_path,
        })
      }}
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
      <label class="flex items-center gap-2 text-xs text-muted-foreground pb-2">
        <input
          v-model="readOnlyInput"
          type="checkbox"
          data-testid="runner-workspace-readonly-input"
        />
        {{ $t('views.WorkspaceFoldersPanel.read_only_label') }}
      </label>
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
      role="status"
      aria-live="polite"
      data-testid="runner-workspace-status"
    >
      {{ statusMessage }}
    </p>

    <p v-if="loading" class="mt-4 text-xs text-muted-foreground">{{ $t('views.WorkspaceFoldersPanel.loading') }}</p>
    <ErrorAlert
      v-else-if="loadError"
      class="mt-4"
      :message="loadError"
      :on-retry="loadFolders"
      data-testid="runner-workspace-error"
    />
    <ul v-else-if="folders.length" class="mt-4 space-y-2">
      <li
        v-for="folder in folders"
        :key="folder.id"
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
        <Button
          variant="danger-text"
          size="sm"
          class="ml-auto"
          :loading="removingId === folder.id"
          :aria-label="$t('views.WorkspaceFoldersPanel.remove_aria', { path: folder.path })"
          data-testid="runner-workspace-remove"
          @click="removeFolder(folder)"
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
  </DataCard>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import DataCard from '../ui/DataCard.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Input from '../ui/Input.vue'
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
  default_workspace_path: string
  default_workspace_exists: boolean
  allowlist_enforced: boolean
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

const pathInput = ref('')
const nameInput = ref('')
const readOnlyInput = ref(false)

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
        read_only: readOnlyInput.value,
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
    statusMessage.value = t('views.WorkspaceFoldersPanel.removed', { path: folder.path })
    await loadFolders()
  } catch (err) {
    actionError.value = formatApiError(err)
  } finally {
    removingId.value = null
  }
}

onMounted(loadFolders)
</script>
