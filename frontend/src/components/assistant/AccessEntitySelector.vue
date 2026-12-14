<template>
  <div class="space-y-3">
    <div class="relative">
      <Input
        :aria-label="placeholder"
        :ref="setInputRef"
        v-model="query"
        type="text"
        :aria-controls="listboxId"
        :aria-activedescendant="activeOptionId"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        :placeholder="placeholder"
        :data-testid="testId"
        @focus="isOpen = true"
        @blur="onBlur"
        @keydown="onInputKeydown"
      />
      <Listbox
        v-if="isOpen && filteredEntities.length > 0"
        ref="listboxRef"
        :options="entityOptions"
        :active-index="activeIndex"
        :aria-label="placeholder"
        class="absolute z-20 mt-1 max-h-48 w-full overflow-y-auto rounded-lg border bg-popover text-popover-foreground shadow-lg"
        :option-class="optionClass"
        @update:active-index="activeIndex = $event"
        @select="onSelect"
        @close="isOpen = false"
      >
        <template #option="{ option }">
          <span class="font-medium">{{ displayLabel(option.value) }}</span>
          <span class="text-muted-foreground">{{ displayDescription(option.value) }}</span>
        </template>
      </Listbox>
      <p
        v-else-if="isOpen && query.trim().length > 0 && filteredEntities.length === 0"
        class="absolute z-20 mt-1 w-full rounded-lg border bg-popover px-3 py-2 text-sm text-muted-foreground shadow-lg"
      >
        {{ noResultsText }}
      </p>
    </div>

    <div v-if="selectedEntities.length === 0" class="rounded-lg border border-dashed p-4 text-center text-sm text-muted-foreground">
      {{ emptyText }}
    </div>
    <div v-else class="table-wrapper">
      <table class="w-full text-left text-sm">
        <thead>
          <tr>
            <th scope="col" class="sr-only">{{ labelField }}</th>
            <th v-if="descriptionField" scope="col" class="sr-only">{{ descriptionField }}</th>
            <th scope="col" class="sr-only">{{ $t('common.remove') }}</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-border">
          <tr
            v-for="entity in selectedEntities"
            :key="entity.id"
            class="hover:bg-muted/30 transition-colors"
          >
            <td class="table-cell font-medium">{{ displayLabel(entity) }}</td>
            <td v-if="descriptionField" class="table-cell text-muted-foreground">
              {{ displayDescription(entity) }}
            </td>
            <td class="table-cell-numeric">
              <button
                type="button"
                class="rounded p-1 text-muted-foreground hover:text-destructive transition-colors"
                :aria-label="`Remove ${displayLabel(entity)}`"
                :title="`Remove ${displayLabel(entity)}`"
                @click="remove(entity.id)"
              >
                <svg class="h-4 w-4" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
                  <path d="M18 6 6 18" /><path d="m6 6 12 12" />
                </svg>
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onUnmounted, watch } from 'vue'
import Input from '../ui/Input.vue'
import Listbox, { type ListboxExposed, type ListboxOption } from '../ui/Listbox.vue'

/**
 * A selectable entity row. The selector is generic over the label and
 * description columns, so only the id is known up front; every other field is
 * read by name and narrowed to display text.
 */
interface AccessEntity {
  id: string
  [field: string]: unknown
}

const props = withDefaults(defineProps<{
  modelValue: string[]
  entities?: AccessEntity[]
  labelField: string
  descriptionField?: string
  placeholder?: string
  noResultsText?: string
  emptyText?: string
  testId?: string
}>(), {
  entities: () => [],
  descriptionField: '',
  placeholder: 'Search...',
  noResultsText: 'No results found',
  emptyText: 'No items selected',
  testId: '',
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: string[]): void
}>()

const query = ref('')
const isOpen = ref(false)
const inputRef = ref<HTMLInputElement | null>(null)
const listboxRef = ref<ListboxExposed | null>(null)
const activeIndex = ref(0)

/** Read a label/description column as display text; a non-string value renders as empty. */
function fieldText(entity: AccessEntity, field: string): string {
  const value = entity[field]
  return typeof value === 'string' ? value : ''
}

// `Input` renders a PrimeVue InputText, so a template ref resolves to the
// component instance; keep the native element for the imperative focus call.
function setInputRef(el: unknown): void {
  const root = (el as { $el?: unknown } | null)?.$el
  inputRef.value = (root ?? el) as HTMLInputElement | null
}

const selectedIds = computed({
  get: () => props.modelValue,
  set: (val) => emit('update:modelValue', val),
})

const selectedSet = computed(() => new Set(selectedIds.value))

const availableEntities = computed(() =>
  props.entities.filter(e => !selectedSet.value.has(e.id))
)

const filteredEntities = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return availableEntities.value
  return availableEntities.value.filter(e => {
    const label = fieldText(e, props.labelField).toLowerCase()
    const desc = props.descriptionField ? fieldText(e, props.descriptionField).toLowerCase() : ''
    return label.includes(q) || desc.includes(q)
  })
})

const selectedEntities = computed(() =>
  props.entities.filter(e => selectedSet.value.has(e.id))
)

// The listbox owns the ARIA wiring; the focused input reads the ids back off
// the exposed instance so `aria-activedescendant` follows the active row.
const entityOptions = computed<ListboxOption<AccessEntity>[]>(() =>
  filteredEntities.value.map(entity => ({ value: entity })),
)
const listboxId = computed(() => listboxRef.value?.listboxId)
const activeOptionId = computed(() => listboxRef.value?.activeOptionId)

// Selection follows the active option, so keep the index inside the filtered
// range as the query narrows the list (the Enter target is the active row).
watch(filteredEntities, (entities) => {
  if (entities.length === 0) {
    activeIndex.value = 0
  } else if (activeIndex.value > entities.length - 1) {
    activeIndex.value = entities.length - 1
  }
})

function optionClass(
  _option: ListboxOption<AccessEntity>,
  _index: number,
  active: boolean,
): string {
  return [
    'flex w-full items-center gap-2 px-3 py-2 text-left text-sm transition-colors',
    active ? 'bg-accent text-accent-foreground' : 'hover:bg-accent',
  ].join(' ')
}

function displayLabel(entity: AccessEntity): string {
  return fieldText(entity, props.labelField) || entity.id
}

function displayDescription(entity: AccessEntity): string {
  const description = fieldText(entity, props.descriptionField)
  return props.descriptionField && description
    ? `(${description})`
    : ''
}

function select(entity: AccessEntity) {
  if (selectedSet.value.has(entity.id)) return
  selectedIds.value = [...selectedIds.value, entity.id]
  query.value = ''
  activeIndex.value = 0
  inputRef.value?.focus()
}

function onSelect(option: ListboxOption<AccessEntity>) {
  select(option.value)
}

function selectFirst() {
  if (filteredEntities.value.length > 0) {
    select(filteredEntities.value[0])
  }
}

// The input keeps focus throughout, so the listbox's keyboard contract is
// invoked from here rather than from a focusable option row. With the dropdown
// closed (no listbox mounted) Enter keeps its old behaviour: select the first
// filtered entity.
function onInputKeydown(event: KeyboardEvent) {
  if (listboxRef.value) {
    listboxRef.value.handleKeydown(event)
    return
  }
  if (event.key.toLowerCase() === 'enter') {
    event.preventDefault()
    selectFirst()
    return
  }
  if (event.key.toLowerCase() === 'escape') {
    event.preventDefault()
    isOpen.value = false
  }
}

function remove(id: string) {
  selectedIds.value = selectedIds.value.filter(sid => sid !== id)
}

let blurTimer: ReturnType<typeof setTimeout> | null = null

function onBlur() {
  if (blurTimer) clearTimeout(blurTimer)
  blurTimer = setTimeout(() => { isOpen.value = false }, 180)
}

onUnmounted(() => {
  if (blurTimer) clearTimeout(blurTimer)
})
</script>
