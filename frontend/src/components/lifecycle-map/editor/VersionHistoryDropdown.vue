<template>
  <div class="relative">
    <MenuButton
      v-model:open="open"
      aria-haspopup="menu"
      class="flex items-center gap-1 rounded-md px-2 py-1 text-xs text-muted-foreground hover:bg-accent"
      :panel-label="$t('components.lifecycle-map.editor.VersionHistoryDropdown.version_history')"
      panel-class="absolute left-0 top-full z-20 mt-1 w-64 rounded-lg border bg-card shadow-lg"
    >
      <template #trigger>
        <HistoryIcon class="h-3.5 w-3.5" />
        v{{ currentVersionNumber }}
        <ChevronDownIcon class="h-3 w-3" />
      </template>

      <template #panel="{ close }">
        <div role="presentation" class="border-b px-3 py-2 text-xs font-medium text-muted-foreground">{{ $t('components.lifecycle-map.editor.VersionHistoryDropdown.version_history') }}</div>
        <div role="presentation" class="max-h-48 overflow-y-auto">
          <MenuItem
            v-for="v in sortedVersions"
            :key="v.id"
            :data-testid="`version-history-item-${v.id}`"
            :class="[
              'flex w-full items-center justify-between px-3 py-2 text-left text-xs hover:bg-accent',
              v.id === currentVersionId ? 'bg-accent font-medium' : '',
            ]"
            @click="onItemClick($event, v.id, close)"
            @keydown.enter="onItemKeydown($event, v.id, close)"
            @keydown.space.prevent="onItemKeydown($event, v.id, close)"
          >
            <span>v{{ v.version_number }}</span>
            <span class="text-muted-foreground">{{ formatDate(v.created_at) }}</span>
          </MenuItem>
        </div>
        <div v-if="!versions.length" role="presentation" class="px-3 py-2 text-xs text-muted-foreground">
          {{ $t('components.lifecycle-map.editor.VersionHistoryDropdown.no_versions') }}
        </div>
      </template>
    </MenuButton>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { History as HistoryIcon, ChevronDown as ChevronDownIcon } from '@lucide/vue'
import MenuButton from '../../ui/MenuButton.vue'
import MenuItem from '../../ui/MenuItem.vue'
import type { LifecycleMapVersion } from '../../../types/lifecycleMap'
import { formatDateShort } from '../../../lib/formatDate'

const props = defineProps<{
  versions: LifecycleMapVersion[]
  currentVersionId: string
}>()

const emit = defineEmits<{
  select: [versionId: string]
}>()

const open = ref(false)

const currentVersionNumber = computed(() => {
  const v = props.versions.find(v => v.id === props.currentVersionId)
  return v?.version_number ?? 1
})

const sortedVersions = computed(() =>
  [...props.versions].sort((a, b) => b.version_number - a.version_number)
)

function formatDate(dateStr: string) {
  try {
    const d = new Date(dateStr)
    if (Number.isNaN(d.getTime())) return '?'
    return formatDateShort(d)
  } catch {
    return '?'
  }
}

function selectVersion(versionId: string, close: (restoreFocus?: boolean) => void) {
  emit('select', versionId)
  close(true)
}

// MenuItem re-emits its keyboard activation as a click, carrying the original
// KeyboardEvent; the explicit keydown handler below is the keyboard path, so a
// pointer click is the only thing that activates through `@click`. Without the
// split a single Enter/Space press would select the version twice.
function onItemClick(event: Event, versionId: string, close: (restoreFocus?: boolean) => void) {
  if (!(event instanceof MouseEvent)) return
  selectVersion(versionId, close)
}

function onItemKeydown(event: KeyboardEvent, versionId: string, close: (restoreFocus?: boolean) => void) {
  if (event.repeat) return
  event.preventDefault()
  selectVersion(versionId, close)
}
</script>
