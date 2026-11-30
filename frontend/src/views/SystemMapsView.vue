<template>
  <div class="h-[calc(100vh-3.5rem)] h-chrome-dvh bg-background flex flex-col">
    <div class="page-wide">
      <PageHeader
        :title="$t('views.SystemMapsView.title')"
        :subtitle="$t('views.SystemMapsView.subtitle')"
      >
        <template #right>
          <span class="rounded bg-muted px-2 py-1 text-xs font-medium text-muted-foreground" data-testid="system-maps-beta-preview">{{ $t('views.SystemMapsView.beta_preview') }}</span>
          <div v-if="store.hasAccess" class="flex items-center gap-2">
            <Button
              variant="secondary"
              class="rounded-md border px-3 py-2 text-sm font-medium disabled:opacity-60"
              :disabled="discovering"
              @click="discoverSystem"
              data-testid="system-maps-discover"
            >
              {{ discovering ? $t('views.SystemMapsView.discovering') : $t('views.SystemMapsView.discover_my_system') }}
            </Button>
            <Button variant="primary" class="rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground" @click="openCreateDialog" data-testid="system-maps-create">{{ $t('views.SystemMapsView.create_map') }}</Button>
          </div>
          <span v-else-if="store.hasReadAccess" class="rounded bg-muted px-2.5 py-1.5 text-xs text-muted-foreground" data-testid="system-maps-read-only">{{ $t('views.SystemMapsView.read_only') }}</span>
        </template>
      </PageHeader>
    </div>

    <div class="flex flex-1 min-h-0">
      <main class="flex-1 page-wide min-w-0 overflow-y-auto">
        <ErrorAlert
          v-if="actionError"
          :message="actionError"
          :on-dismiss="clearActionError"
          :dismiss-label="$t('common.dismiss')"
          class="mb-3"
        />

        <!-- A 402 feature_required is an entitlement answer, not a transient
             failure: show the honest unavailable state and never offer a retry
             that cannot succeed. -->
        <div
          v-if="unavailable"
          class="rounded-lg border bg-muted/40 p-4 text-sm text-muted-foreground"
          aria-live="polite"
        >
          {{ $t('views.SystemMapsView.unavailable') }}
        </div>

        <ErrorAlert v-else-if="error" :message="error" :on-retry="loadMaps" />

        <TableSkeleton
          v-else-if="loading"
          :columns="store.hasAccess ? 5 : 4"
          :rows="5"
          :aria-label="$t('common.loading')"
          data-testid="system-maps-loading"
        />

        <template v-else>
          <EmptyState v-if="maps.length === 0" :title="$t('views.SystemMapsView.no_maps')" :description="$t('views.SystemMapsView.empty_hint')" />

          <template v-else>
            <div class="table-wrapper">
              <table class="w-full text-left text-sm">
                <thead>
                  <tr>
                    <th class="table-header">{{ $t('views.SystemMapsView.name') }}</th>
                    <th class="table-header">{{ $t('views.SystemMapsView.description') }}</th>
                    <th class="table-header">{{ $t('views.SystemMapsView.status') }}</th>
                    <th class="table-header">{{ $t('views.SystemMapsView.last_updated') }}</th>
                    <th v-if="store.hasAccess || actionMenuForId !== null" class="table-header table-cell-numeric">{{ $t('views.SystemMapsView.actions_header') }}</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-border">
                  <tr
                    v-for="map in maps"
                    :key="map.id"
                    class="cursor-pointer hover:bg-muted/30 transition-colors"
                    tabindex="0"
                    @click="openMap(map)"
                    @keydown.enter="openMap(map)"
                    @keydown.space.prevent="openMap(map)"
                    :data-testid="`system-map-row-${map.id}`"
                  >
                    <td class="table-cell font-medium">{{ map.name }}</td>
                    <td class="table-cell text-muted-foreground">{{ map.description ?? '—' }}</td>
                    <td class="table-cell">
                      <span class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium" :class="map.published_revision_id ? 'bg-success/10 text-success-text' : 'bg-warning/10 text-warning-text'">
                        <span class="h-1.5 w-1.5 rounded-full" :class="map.published_revision_id ? 'bg-success' : 'bg-warning'" aria-hidden="true" />
                        {{ $t('views.SystemMapsView.' + (map.published_revision_id ? 'published' : 'draft')) }}
                      </span>
                    </td>
                    <td class="table-cell text-muted-foreground">{{ formatDate(map.updated_at) }}</td>
                    <td v-if="store.hasAccess || actionMenuForId === map.id" class="table-cell-numeric">
                      <MenuButton
                        :open="actionMenuForId === map.id"
                        aria-haspopup="menu"
                        stop-propagation
                        panel-placement="anchored"
                        class="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
                        panel-class="z-50 w-44 rounded-lg border border-border bg-card py-1 shadow-lg"
                        :panel-label="$t('views.SystemMapsView.actions', { name: map.name })"
                        :data-testid="`system-map-action-${map.id}`"
                        :aria-label="$t('views.SystemMapsView.actions', { name: map.name })"
                        @update:open="onActionMenuOpen(map, $event)"
                      >
                        <template #trigger>
                          <MoreVertical class="h-3.5 w-3.5" aria-hidden="true" />
                        </template>
                        <template #panel="{ close }">
                          <template v-for="(item, index) in actionMenuItems" :key="index">
                            <hr v-if="item.separator" class="my-1 border-border" />
                            <MenuItem
                              v-else
                              :class="`flex w-full items-center px-3 py-2 text-left text-sm hover:bg-accent ${item.class ?? ''}`"
                              @click="onActionMenuClick($event, item, close)"
                              @keydown.enter="onActionMenuKeydown($event, item, close)"
                              @keydown.space.prevent="onActionMenuKeydown($event, item, close)"
                            >
                              {{ item.label }}
                            </MenuItem>
                          </template>
                        </template>
                      </MenuButton>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </template>

        <!-- FAR-2751: keep the footer OUTSIDE the loading swap above, so the
             Pagination `page X of Y` polite live region survives a page load.
             Re-mounting the region with the new text already present is not
             announced; a text change inside a persistent node is. The controls
             are disabled during the fetch instead of disappearing with it. -->
        <div
          v-if="!error && !unavailable && maps.length > 0 && total > pageSize"
          class="flex items-center justify-end mt-4 px-4 pb-4"
          data-testid="system-maps-pagination"
        >
          <Pagination
            :has-prev="page > 1 && !loading"
            :has-next="page < Math.ceil(total / pageSize) && !loading"
            :page-label="$t('views.SystemMapsView.page_of', { page: page, total: Math.ceil(total / pageSize) })"
            :prev-label="$t('common.previous')"
            :next-label="$t('common.next')"
            prev-testid="system-maps-prev"
            next-testid="system-maps-next"
            @prev="loadMaps(page - 1)"
            @next="loadMaps(page + 1)"
          />
        </div>
      </main>
    </div>


    <!-- Create Map Dialog -->
    <FormDialog
      v-model:open="createDialogOpen"
      :title="$t('views.SystemMapsView.create_map')"
      :confirm-text="$t('common.create')"
      :confirm-loading-text="$t('common.creating')"
      :loading="creating"
      cancel-test-id="system-map-create-cancel"
      confirm-test-id="system-map-create-submit"
      @confirm="submitCreate"
    >
      <form @submit.prevent="submitCreate" class="w-full space-y-4" data-testid="system-map-create-dialog">
        <div>
          <label :for="nameId" class="block text-sm font-medium mb-1">{{ $t('views.SystemMapsView.name') }} <span class="text-destructive">*</span></label>
          <InputText :id="nameId" v-model="createForm.name" class="w-full" :placeholder="$t('views.SystemMapsView.name_placeholder')" :aria-required="true" data-testid="system-map-create-name" />
        </div>
        <div>
          <label :for="descId" class="block text-sm font-medium mb-1">{{ $t('views.SystemMapsView.description') }}</label>
          <Textarea :id="descId" v-model="createForm.description" class="w-full" :placeholder="$t('views.SystemMapsView.description_placeholder')" rows="3" data-testid="system-map-create-description" />
        </div>
      </form>
    </FormDialog>

    <!-- Delete Confirmation -->
    <FormDialog
      v-model:open="deleteDialogOpen"
      :title="$t('views.SystemMapsView.delete')"
      :description="deleteDialog.map ? $t('views.SystemMapsView.delete_confirm', { name: deleteDialog.map.name }) : ''"
      :confirmText="$t('common.delete')"
      confirmSeverity="danger"
      :loading="deleting"
      cancelTestId="system-map-delete-cancel"
      confirmTestId="system-map-delete-confirm-btn"
      @confirm="executeDelete"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useSystemMapsStore } from '../stores/systemMaps'
import PageHeader from '../components/shared/PageHeader.vue'
import Button from '../components/ui/Button.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import Pagination from '../components/shared/Pagination.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import MenuButton from '../components/ui/MenuButton.vue'
import MenuItem from '../components/ui/MenuItem.vue'
import InputText from 'primevue/inputtext'
import Textarea from 'primevue/textarea'
import { MoreVertical } from '@lucide/vue'
import type { SystemMap } from '../stores/systemMaps'

const router = useRouter()
const store = useSystemMapsStore()
const { t } = useI18n()

const createDialogOpen = ref(false)
const createForm = ref({ name: '', description: '' })
const creating = ref(false)
const nameId = 'system-map-create-name'
const descId = 'system-map-create-description'
const actionMenuMap = ref<SystemMap | null>(null)
const actionMenuForId = ref<string | null>(null)
const deleteDialogOpen = ref(false)
const deleteDialog = ref<{ map: SystemMap | null }>({ map: null })
const deleting = ref(false)
const actionError = ref<string | null>(null)
const discovering = ref(false)

const maps = computed(() => store.maps)
const total = computed(() => store.total)
const page = computed(() => store.page)
const pageSize = computed(() => store.pageSize)
const loading = computed(() => store.loading)
const error = computed(() => store.error)
const unavailable = computed(() => store.unavailable)

interface ActionMenuItem {
  label?: string
  command?: () => void
  separator?: boolean
  class?: string
}

const actionMenuItems = computed<ActionMenuItem[]>(() => {
  const map = actionMenuMap.value
  if (!map) return []
  if (!store.hasAccess) return [{ label: t('views.SystemMapsView.view'), command: () => openMap(map) }]
  return [
    { label: t('views.SystemMapsView.view'), command: () => openMap(map) },
    { label: t('views.SystemMapsView.edit'), command: () => openMap(map) },
    { label: t('views.SystemMapsView.discover'), command: () => runDiscovery(map) },
    { separator: true },
    { label: t('views.SystemMapsView.delete'), class: 'text-destructive', command: () => confirmDelete(map) },
  ]
})

function clearActionError(): void { actionError.value = null }
function formatDate(iso: string): string { return new Date(iso).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) }

async function loadMaps(nextPage = 1): Promise<void> {
  await store.fetchMaps(nextPage)
}

async function openMap(map: SystemMap): Promise<void> { await router.push(`/system-maps/${map.id}`) }

/**
 * Discovery persists an unpublished draft, so send the operator to the draft's
 * detail view with the review panel open. This lives on the System Maps page
 * (not the dashboard) because it is the surface that owns map authoring.
 */
async function discoverSystem(): Promise<void> {
  if (discovering.value) return
  discovering.value = true
  actionError.value = null
  try {
    const report = await store.discover()
    await router.push(`/system-maps/${report.draft_map_id}?discovery=1`)
  } catch (err: unknown) {
    actionError.value = err instanceof Error ? err.message : t('views.SystemMapsView.discover_failed')
  } finally {
    discovering.value = false
  }
}

function openCreateDialog(): void {
  createForm.value = { name: '', description: '' }
  createDialogOpen.value = true
}

async function submitCreate(): Promise<void> {
  if (!createForm.value.name.trim()) return
  creating.value = true
  actionError.value = null
  try {
    await store.createMap(createForm.value.name.trim(), createForm.value.description.trim())
    createDialogOpen.value = false
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : t('views.SystemMapsView.create_failed')
  } finally { creating.value = false }
}

function onActionMenuOpen(map: SystemMap, open: boolean): void {
  if (open) {
    actionMenuMap.value = map
    actionMenuForId.value = map.id
    return
  }
  if (actionMenuForId.value === map.id) actionMenuForId.value = null
}

function runAction(item: ActionMenuItem, close: (restoreFocus?: boolean) => void): void {
  close(true)
  item.command?.()
}

// MenuItem re-emits its keyboard activation as a click, carrying the original
// KeyboardEvent; the explicit keydown handler below is the keyboard path, so
// only a real pointer click runs the command through `@click`. Without the
// split one Enter/Space press would fire the action twice (delete included).
function onActionMenuClick(event: Event, item: ActionMenuItem, close: (restoreFocus?: boolean) => void): void {
  if (!(event instanceof MouseEvent)) return
  runAction(item, close)
}

function onActionMenuKeydown(event: KeyboardEvent, item: ActionMenuItem, close: (restoreFocus?: boolean) => void): void {
  if (event.repeat) return
  event.preventDefault()
  runAction(item, close)
}

async function runDiscovery(map: SystemMap): Promise<void> {
  actionError.value = null
  try {
    await store.discover(`Discovered ${map.name}`, `Discovery from ${new Date().toISOString()}`)
    await router.push(`/system-maps/${store.activeMap?.id ?? map.id}`)
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : t('views.SystemMapsView.discover')
  }
}

function confirmDelete(map: SystemMap): void {
  deleteDialog.value = { map }
  deleteDialogOpen.value = true
}

async function executeDelete(): Promise<void> {
  const map = deleteDialog.value.map
  if (!map) return
  deleting.value = true
  actionError.value = null
  try {
    await store.deleteMap(map.id)
    deleteDialogOpen.value = false
    deleteDialog.value = { map: null }
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : t('views.SystemMapsView.delete_failed')
  } finally { deleting.value = false }
}

onMounted(() => { void store.fetchAccess().then(() => loadMaps()) })
</script>
