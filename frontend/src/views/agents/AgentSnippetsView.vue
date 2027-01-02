<template>
  <div class="page-wide py-8">
    <AgentsPageHeader :title="$t('views.AgentSnippetsView.title')" :subtitle="$t('views.AgentSnippetsView.subtitle')">
      <template #right>
        <Button v-if="isOperator" data-testid="snippet-new-button" @click="openCreate">
          {{ $t('views.AgentSnippetsView.new_snippet') }}
        </Button>
      </template>
    </AgentsPageHeader>

    <div class="mt-6 grid gap-4 lg:grid-cols-[15rem_minmax(0,1fr)]" data-testid="snippet-library">
      <BaseCard as="aside" padding="md" :aria-label="$t('views.AgentSnippetsView.folders_aria_label')">
        <div class="mb-3 flex items-center justify-between gap-2">
          <h2 class="text-sm font-semibold">{{ $t('views.AgentSnippetsView.folders') }}</h2>
          <Button
            v-if="isOperator"
            variant="ghost"
            size="xs"
            :ariaLabel="$t('views.AgentSnippetsView.new_folder')"
            data-testid="snippet-new-folder-button"
            @click="openFolderCreate"
          >
            <Plus :size="15" aria-hidden="true" />
          </Button>
        </div>
        <Button
          type="button"
          variant="ghost"
          class="mb-1 w-full justify-start rounded px-2 py-1.5 text-left text-sm hover:bg-accent"
          :class="{ 'bg-accent font-medium': !selectedFolder }"
          :aria-pressed="!selectedFolder"
          data-testid="snippet-folder-all"
          @click="selectFolder(null)"
        >
          {{ $t('views.AgentSnippetsView.all_snippets') }}
        </Button>
        <div v-if="folders.length" class="space-y-0.5" data-testid="snippet-folder-list">
          <Button
            v-for="folder in folders"
            :key="folder.id"
            type="button"
            variant="ghost"
            class="flex w-full items-center justify-start gap-2 rounded px-2 py-1.5 text-left text-sm hover:bg-accent"
            :class="{ 'bg-accent font-medium': selectedFolder === folder.id }"
            :aria-pressed="selectedFolder === folder.id"
            :data-testid="`snippet-folder-${folder.id}`"
            @click="selectFolder(folder.id)"
          >
            <Folder :size="14" aria-hidden="true" />
            <span class="min-w-0 truncate">{{ folder.name }}</span>
          </Button>
        </div>
        <p v-else class="mt-2 text-xs text-muted-foreground" data-testid="snippet-folders-empty">
          {{ $t('views.AgentSnippetsView.no_folders') }}
        </p>
      </BaseCard>

      <section class="min-w-0 space-y-4">
        <BaseCard class="flex flex-col gap-3 sm:flex-row sm:items-center" padding="md">
          <label class="flex min-w-0 flex-1 items-center gap-2 rounded-md border border-input bg-background px-3 py-2 focus-within:ring-2 focus-within:ring-ring">
            <Search :size="16" aria-hidden="true" class="shrink-0 text-muted-foreground" />
            <span class="sr-only">{{ $t('views.AgentSnippetsView.search_label') }}</span>
            <Input
              :model-value="search"
              type="search"
              class="min-w-0 flex-1 bg-transparent text-sm focus-visible:outline-none"
              :placeholder="$t('views.AgentSnippetsView.search_placeholder')"
              data-testid="snippet-search"
              @update:model-value="onSearchUpdate"
            />
          </label>
          <fieldset class="flex min-w-0 flex-wrap gap-2" data-testid="snippet-tag-filters">
            <legend class="sr-only">{{ $t('views.AgentSnippetsView.tag_filters_aria_label') }}</legend>
            <Button
              v-for="tag in availableTags"
              :key="tag"
              type="button"
              variant="ghost"
              size="sm"
              class="rounded-full border px-3 py-1 text-xs hover:bg-accent"
              :class="{ 'border-primary bg-primary/10 font-medium': selectedTag === tag }"
              :aria-pressed="selectedTag === tag"
              :data-testid="`snippet-tag-${tag}`"
              @click="selectTag(tag)"
            >
              {{ tag }}
            </Button>
            <Button
              v-if="selectedTag"
              type="button"
              variant="link"
              size="sm"
              class="rounded-full px-3 py-1 text-xs text-muted-foreground"
              data-testid="snippet-clear-tag"
              @click="selectTag(null)"
            >
              {{ $t('views.AgentSnippetsView.clear_filter') }}
            </Button>
          </fieldset>
        </BaseCard>

        <BaseCard v-if="loading" padding="lg" aria-live="polite" data-testid="snippet-loading">
          <span class="sr-only">{{ $t('views.AgentSnippetsView.loading') }}</span>
          <div class="space-y-3" aria-hidden="true">
            <SkeletonBlock height-class="h-4 w-40" />
            <SkeletonBlock height-class="h-24 w-full" />
          </div>
        </BaseCard>
        <ErrorAlert v-else-if="error" :message="error" :on-retry="loadLibrary" retry-test-id="snippet-retry" />
        <EmptyState
          v-else-if="!snippets.length && !search && !selectedTag && !selectedFolder"
          variant="bare"
          :title="$t('views.AgentSnippetsView.empty_title')"
          :description="$t('views.AgentSnippetsView.empty_description')"
          data-testid="snippet-empty"
        >
          <Button v-if="isOperator" data-testid="snippet-empty-create" @click="openCreate">{{ $t('views.AgentSnippetsView.new_snippet') }}</Button>
        </EmptyState>
        <EmptyState
          v-else-if="!snippets.length && !search && !selectedTag"
          variant="bare"
          :title="$t('views.AgentSnippetsView.folder_empty_title')"
          :description="$t('views.AgentSnippetsView.folder_empty_description')"
          data-testid="snippet-folder-empty"
        >
          <Button v-if="isOperator" data-testid="snippet-folder-empty-create" @click="openCreate">{{ $t('views.AgentSnippetsView.new_snippet') }}</Button>
        </EmptyState>
        <EmptyState
          v-else-if="!snippets.length"
          variant="bare"
          :title="$t('views.AgentSnippetsView.no_matches_title')"
          :description="$t('views.AgentSnippetsView.no_matches_description')"
          data-testid="snippet-no-matches"
        />
        <div v-else class="grid gap-4 xl:grid-cols-[minmax(12rem,0.8fr)_minmax(0,1.2fr)]" data-testid="snippet-content">
          <fieldset class="min-w-0 space-y-2" data-testid="snippet-list">
            <legend class="sr-only">{{ $t('views.AgentSnippetsView.snippets_aria_label') }}</legend>
            <Button
              v-for="snippet in snippets"
              :key="snippet.id"
              type="button"
              variant="plain"
              class="w-full justify-start rounded-lg border bg-card p-3 text-left hover:border-primary"
              :class="{ 'border-primary ring-1 ring-primary/30': selected?.id === snippet.id }"
              :aria-pressed="selected?.id === snippet.id"
              :data-testid="`snippet-item-${snippet.id}`"
              @click="selectSnippet(snippet)"
            >
              <span class="flex w-full flex-col items-stretch gap-2">
                <span class="flex items-start justify-between gap-2">
                  <span class="min-w-0 truncate text-sm font-medium">{{ snippet.name }}</span>
                  <span class="shrink-0 text-xs text-muted-foreground">{{ kindLabel(snippet.kind) }}</span>
                </span>
                <span class="flex flex-wrap gap-1">
                  <span v-for="tag in snippet.tags" :key="tag" class="rounded-full bg-muted px-2 py-0.5 text-[11px]">{{ tag }}</span>
                </span>
              </span>
            </Button>
          </fieldset>

          <BaseCard v-if="selected" as="article" padding="md" data-testid="snippet-viewer">
            <CardHeader
              :title="selected.name"
              :description="`${selected.slug} · ${kindLabel(selected.kind)}`"
              heading-level="h2"
              size="sm"
            >
              <template v-if="isOperator" #actions>
                <Button variant="secondary" size="sm" data-testid="snippet-edit-button" @click="openEdit">{{ $t('views.AgentSnippetsView.edit') }}</Button>
                <Button variant="danger-text" size="sm" data-testid="snippet-delete-button" @click="requestDelete">{{ $t('views.AgentSnippetsView.delete') }}</Button>
              </template>
            </CardHeader>
            <div class="mt-4 flex flex-wrap gap-1" data-testid="snippet-viewer-tags">
              <span v-for="tag in selected.tags" :key="tag" class="rounded-full bg-primary/10 px-2 py-1 text-xs">{{ tag }}</span>
            </div>
            <textarea readonly rows="2" :value="selected.latest_version?.body ?? ''" :aria-label="$t('views.AgentSnippetsView.source')" class="field-sizing-content mt-4 block max-h-[32rem] w-full resize-none overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-4 font-mono text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" data-testid="snippet-source" />
          </BaseCard>
        </div>
        <p class="text-sm text-muted-foreground" aria-live="polite" data-testid="snippet-status">{{ statusMessage }}</p>
      </section>
    </div>

    <ModalDialog v-model:visible="editorOpen" :header="$t(editorMode === 'create' ? 'views.AgentSnippetsView.create_title' : 'views.AgentSnippetsView.edit_title')" data-testid="snippet-editor-dialog">
      <form class="space-y-4" @submit.prevent="saveSnippet">
        <div class="space-y-1">
          <label for="snippet-name" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.name') }}</label>
          <Input id="snippet-name" v-model="draft.name" required data-testid="snippet-editor-name" />
        </div>
        <div v-if="editorMode === 'create'" class="space-y-1">
          <label for="snippet-slug" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.slug') }}</label>
          <Input id="snippet-slug" v-model="draft.slug" required data-testid="snippet-editor-slug" />
        </div>
        <div v-if="editorMode === 'create'" class="space-y-1">
          <label for="snippet-kind" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.kind') }}</label>
          <AppSelect
            id="snippet-kind"
            v-model="draft.kind"
            :options="kindOptions"
            option-label="label"
            option-value="value"
            class="w-full"
            data-testid="snippet-editor-kind"
          />
        </div>
        <div class="space-y-1">
          <label for="snippet-folder" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.folder') }}</label>
          <AppSelect
            id="snippet-folder"
            v-model="draft.folderId"
            :options="folderOptions"
            option-label="label"
            option-value="value"
            class="w-full"
            data-testid="snippet-editor-folder"
          />
        </div>
        <div class="space-y-1">
          <label for="snippet-tags" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.tags') }}</label>
          <Input id="snippet-tags" v-model="draft.tagsText" :placeholder="$t('views.AgentSnippetsView.tags_placeholder')" data-testid="snippet-editor-tags" />
        </div>
        <div class="space-y-1">
          <label for="snippet-body" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.source') }}</label>
          <Textarea id="snippet-body" v-model="draft.body" rows="12" class="w-full font-mono text-sm" data-testid="snippet-editor-body" />
        </div>
        <p v-if="saveError" class="text-sm text-destructive-text" role="alert" aria-live="assertive" data-testid="snippet-editor-error">{{ saveError }}</p>
        <div class="flex justify-end gap-2">
          <Button type="button" variant="secondary" data-testid="snippet-editor-cancel" @click="editorOpen = false">{{ $t('views.AgentSnippetsView.cancel') }}</Button>
          <Button type="submit" :loading="saving" data-testid="snippet-editor-save">{{ $t('views.AgentSnippetsView.save') }}</Button>
        </div>
      </form>
    </ModalDialog>

    <ModalDialog v-model:visible="folderEditorOpen" :header="$t('views.AgentSnippetsView.new_folder')" data-testid="snippet-folder-dialog">
      <form class="space-y-4" @submit.prevent="saveFolder">
        <div class="space-y-1">
          <label for="folder-name" class="text-sm font-medium">{{ $t('views.AgentSnippetsView.folder_name') }}</label>
          <Input id="folder-name" v-model="folderName" required data-testid="snippet-folder-name" />
        </div>
        <p v-if="folderError" class="text-sm text-destructive-text" role="alert" aria-live="assertive" data-testid="snippet-folder-error">{{ folderError }}</p>
        <div class="flex justify-end gap-2">
          <Button type="button" variant="secondary" data-testid="snippet-folder-cancel" @click="folderEditorOpen = false">{{ $t('views.AgentSnippetsView.cancel') }}</Button>
          <Button type="submit" :loading="savingFolder" data-testid="snippet-folder-save">{{ $t('views.AgentSnippetsView.save_folder') }}</Button>
        </div>
      </form>
    </ModalDialog>

    <ModalDialog v-model:visible="deleteOpen" :header="$t('views.AgentSnippetsView.delete_title')" data-testid="snippet-delete-dialog">
      <p class="text-sm">{{ $t('views.AgentSnippetsView.delete_warning', { name: deleteTargetName }) }}</p>
      <p v-if="deleteError" class="mt-3 text-sm text-destructive-text" role="alert" aria-live="assertive" data-testid="snippet-delete-error">{{ deleteError }}</p>
      <div class="mt-5 flex justify-end gap-2">
        <Button variant="secondary" data-testid="snippet-delete-cancel" @click="deleteOpen = false">{{ $t('views.AgentSnippetsView.cancel') }}</Button>
        <Button variant="danger" :loading="deleting" data-testid="snippet-delete-confirm" @click="deleteSnippet">{{ $t('views.AgentSnippetsView.confirm_delete') }}</Button>
      </div>
    </ModalDialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import type { LocationQueryRaw } from 'vue-router'
import { Folder, Plus, Search } from '@lucide/vue'
import AgentsPageHeader from '../../components/agents/AgentsPageHeader.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import BaseCard from '../../components/ui/BaseCard.vue'
import Button from '../../components/ui/Button.vue'
import CardHeader from '../../components/ui/CardHeader.vue'
import Input from '../../components/ui/Input.vue'
import Textarea from '../../components/ui/Textarea.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import ModalDialog from '../../components/shared/ModalDialog.vue'
import SkeletonBlock from '../../components/shared/SkeletonBlock.vue'
import { useCurrentUser } from '../../composables/useCurrentUser'
import { api, type components } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { resolveDefaultWorkspaceId } from '../../lib/api/workspaces'

type Snippet = components['schemas']['SnippetResponse']
type FolderResponse = components['schemas']['SnippetFolderResponse']
type Kind = 'role' | 'guidance'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const { isOperator } = useCurrentUser()
const snippets = ref<Snippet[]>([])
const folders = ref<FolderResponse[]>([])
const selected = ref<Snippet | null>(null)
const search = ref(queryText(route.query.search))
const selectedFolder = ref(queryOptional(route.query.folder))
const selectedTag = ref(queryOptional(route.query.tag))
const loading = ref(false)
const error = ref<string | null>(null)
const statusMessage = ref('')
const editorOpen = ref(false)
const folderEditorOpen = ref(false)
const deleteOpen = ref(false)
const deleteError = ref('')
const deleteTargetId = ref('')
const deleteTargetName = ref('')
const saveError = ref('')
const folderError = ref('')
const saving = ref(false)
const savingFolder = ref(false)
const deleting = ref(false)
const folderName = ref('')
const editorMode = ref<'create' | 'edit'>('create')
const editTargetId = ref('')
const editBaseBody = ref('')
const draft = ref({ name: '', slug: '', kind: 'guidance' as Kind, folderId: '', tagsText: '', body: '' })
let queryLoadRequest = 0
let loadTimer: ReturnType<typeof setTimeout> | undefined
let activeLoadAbortController: AbortController | undefined

const availableTags = computed(() => [...new Set(snippets.value.flatMap((snippet) => snippet.tags ?? []))].sort((a, b) => a.localeCompare(b)))
const kindOptions = computed(() => [
  { value: 'guidance', label: t('views.AgentSnippetsView.kind_guidance') },
  { value: 'role', label: t('views.AgentSnippetsView.kind_role') },
])
const folderOptions = computed(() => [
  { value: '', label: t('views.AgentSnippetsView.no_folder') },
  ...folders.value.map((folder) => ({ value: folder.id, label: folder.name })),
])

function formatError(value: unknown): string {
  return formatApiError(value)
}

function queryText(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function queryOptional(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null
}

function kindLabel(kind: string): string {
  return kind === 'role' ? t('views.AgentSnippetsView.kind_role') : t('views.AgentSnippetsView.kind_guidance')
}

function applyQueryState(query: Record<string, unknown>): boolean {
  const nextSearch = queryText(query.search)
  const nextFolder = queryOptional(query.folder)
  const nextTag = queryOptional(query.tag)
  const changed = nextSearch !== search.value || nextFolder !== selectedFolder.value || nextTag !== selectedTag.value
  search.value = nextSearch
  selectedFolder.value = nextFolder
  selectedTag.value = nextTag
  return changed
}

function currentQuery(): LocationQueryRaw {
  return { search: search.value || undefined, folder: selectedFolder.value || undefined, tag: selectedTag.value || undefined }
}

function cancelScheduledLoad() {
  if (loadTimer) {
    clearTimeout(loadTimer)
    loadTimer = undefined
  }
}

function scheduleLoad() {
  cancelScheduledLoad()
  loadTimer = setTimeout(() => {
    loadTimer = undefined
    void loadLibrary()
  }, 250)
}

async function loadLibrary() {
  cancelScheduledLoad()
  const requestId = ++queryLoadRequest
  activeLoadAbortController?.abort()
  activeLoadAbortController = new AbortController()
  const controller = activeLoadAbortController
  loading.value = true
  error.value = null
  try {
    const [folderResponse, snippetResponse] = await Promise.all([
      api.GET('/api/v1/snippet-folders', { signal: controller.signal }),
      api.GET('/api/v1/snippets', { params: { query: { folder_id: selectedFolder.value, search: search.value || null, tag: selectedTag.value, limit: 100 } }, signal: controller.signal }),
    ])
    if (requestId !== queryLoadRequest) return
    if (folderResponse.error) throw folderResponse.error
    if (snippetResponse.error) throw snippetResponse.error
    folders.value = (folderResponse.data ?? []) as FolderResponse[]
    snippets.value = ((snippetResponse.data as { items?: Snippet[] } | undefined)?.items ?? []) as Snippet[]
    if (!selected.value || !snippets.value.some((item) => item.id === selected.value?.id)) selected.value = snippets.value[0] ?? null
  } catch (error_) {
    if (requestId !== queryLoadRequest) return
    error.value = formatError(error_)
  } finally {
    if (requestId === queryLoadRequest) loading.value = false
  }
}

function replaceQueryAndLoad(query: Record<string, unknown>) {
  applyQueryState(query)
  void router.replace({ query: { ...route.query, ...currentQuery() } })
  scheduleLoad()
}

function updateQuery() {
  replaceQueryAndLoad({ ...route.query, search: search.value || undefined })
}

function onSearchUpdate(value: string | number | null | undefined) {
  search.value = value == null ? '' : String(value)
  updateQuery()
}

function selectFolder(folderId: string | null) {
  replaceQueryAndLoad({ ...route.query, folder: folderId || undefined })
}

function selectTag(tag: string | null) {
  replaceQueryAndLoad({ ...route.query, tag: tag || undefined })
}

function selectSnippet(snippet: Snippet) {
  selected.value = snippet
}

function openCreate() {
  editorMode.value = 'create'
  editTargetId.value = ''
  editBaseBody.value = ''
  saveError.value = ''
  statusMessage.value = ''
  draft.value = { name: '', slug: '', kind: 'guidance', folderId: selectedFolder.value ?? '', tagsText: '', body: '' }
  editorOpen.value = true
}

function openEdit() {
  const current = selected.value as Snippet
  editorMode.value = 'edit'
  editTargetId.value = current.id
  editBaseBody.value = current.latest_version?.body ?? ''
  saveError.value = ''
  statusMessage.value = ''
  draft.value = {
    name: current.name,
    slug: current.slug,
    kind: current.kind === 'role' ? 'role' : 'guidance',
    folderId: current.folder_id ?? '',
    tagsText: (current.tags ?? []).join(', '),
    body: editBaseBody.value,
  }
  editorOpen.value = true
}

function tagValues() {
  return draft.value.tagsText.split(',').map((tag) => tag.trim()).filter(Boolean)
}

async function createSnippet(): Promise<Snippet | null> {
  const workspace_id = await resolveDefaultWorkspaceId()
  const response = await api.POST('/api/v1/snippets', { body: { name: draft.value.name, slug: draft.value.slug, kind: draft.value.kind, workspace_id, folder_id: draft.value.folderId || null, body: draft.value.body || null, tags: tagValues() } })
  if (response.error) throw response.error
  return (response.data as Snippet | undefined) ?? null
}

async function updateSnippet(targetId: string): Promise<Snippet> {
  const response = await api.PATCH('/api/v1/snippets/{snippet_id}', { params: { path: { snippet_id: targetId } }, body: { name: draft.value.name, folder_id: draft.value.folderId || null } })
  if (response.error) throw response.error
  if (draft.value.body !== editBaseBody.value) {
    const version = await api.POST('/api/v1/snippets/{snippet_id}/versions', { params: { path: { snippet_id: targetId } }, body: { body: draft.value.body } })
    if (version.error) throw version.error
    editBaseBody.value = draft.value.body
  }
  const tags = await api.PUT('/api/v1/snippets/{snippet_id}/tags', { params: { path: { snippet_id: targetId } }, body: { tags: tagValues() } })
  if (tags.error) throw tags.error
  return response.data as Snippet
}

async function saveSnippet() {
  saving.value = true
  saveError.value = ''
  statusMessage.value = ''
  const isCreate = editorMode.value === 'create'
  try {
    const snippet = isCreate ? await createSnippet() : await updateSnippet(editTargetId.value)
    editorOpen.value = false
    statusMessage.value = isCreate
      ? t('views.AgentSnippetsView.status_created')
      : t('views.AgentSnippetsView.status_saved')
    await loadLibrary()
    const refreshed = snippet ? snippets.value.find((item) => item.id === snippet.id) : undefined
    selected.value = refreshed ?? (isCreate ? snippet : null)
  } catch (error_) {
    saveError.value = t('views.AgentSnippetsView.save_error', { error: formatError(error_) })
  } finally {
    saving.value = false
  }
}

function openFolderCreate() {
  folderName.value = ''
  folderError.value = ''
  statusMessage.value = ''
  folderEditorOpen.value = true
}

async function saveFolder() {
  savingFolder.value = true
  folderError.value = ''
  try {
    const workspace_id = await resolveDefaultWorkspaceId()
    const response = await api.POST('/api/v1/snippet-folders', { body: { name: folderName.value, workspace_id } })
    if (response.error) throw response.error
    folderEditorOpen.value = false
    statusMessage.value = t('views.AgentSnippetsView.status_folder_created')
    await loadLibrary()
  } catch (error_) {
    folderError.value = t('views.AgentSnippetsView.folder_error', { error: formatError(error_) })
  } finally {
    savingFolder.value = false
  }
}

function requestDelete() {
  const current = selected.value as Snippet
  deleteTargetId.value = current.id
  deleteTargetName.value = current.name
  deleteError.value = ''
  statusMessage.value = ''
  deleteOpen.value = true
}

async function deleteSnippet() {
  const targetId = deleteTargetId.value
  deleting.value = true
  deleteError.value = ''
  try {
    const response = await api.DELETE('/api/v1/snippets/{snippet_id}', { params: { path: { snippet_id: targetId } } })
    if (response.error) throw response.error
    deleteOpen.value = false
    if (selected.value?.id === targetId) selected.value = null
    statusMessage.value = t('views.AgentSnippetsView.status_deleted')
    await loadLibrary()
  } catch (error_) {
    deleteError.value = formatError(error_)
  } finally {
    deleting.value = false
  }
}

watch(
  () => route.fullPath,
  () => {
    const changed = applyQueryState(route.query)
    if (changed) scheduleLoad()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  cancelScheduledLoad()
  activeLoadAbortController?.abort()
  queryLoadRequest += 1
})

onMounted(() => { void loadLibrary() })
</script>
