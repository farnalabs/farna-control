<script lang="ts">
/**
 * One option row. `value` is handed back on `select`; everything else is
 * presentation the caller renders through the `option` slot.
 */
export interface ListboxOption<T = unknown> {
  /** Explicit DOM id, so a caller can keep a stable id for `aria-activedescendant`. */
  id?: string
  /** The value emitted on `select`. */
  value: T
  /** Plain-text label for the slot-less case; the `option` slot renders richer content. */
  label?: string
  /** Optional `data-testid` on the option row, so consumers/e2e can target a row. */
  testid?: string
}

/**
 * What a caller binds through a template ref: the keyboard contract and the
 * ARIA ids the focused input points at. Declared here so a caller's ref has a
 * type without having to instantiate this generic component's type.
 */
export interface ListboxExposed {
  handleKeydown: (event: KeyboardEvent) => void
  activeOptionId: string | undefined
  listboxId: string
  resolvedActiveIndex: number
}

/**
 * Module-scoped so the generated listbox id is unique across EVERY instance on
 * the page. A counter inside `<script setup>` runs once per instance and would
 * repeat the id, making one input's `aria-controls` resolve to another
 * listbox's options (mirrors `Field.vue` / `RadioGroup.vue`).
 */
let listboxCounter = 0

export function nextListboxId(): string {
  listboxCounter += 1
  return `listbox-${listboxCounter}`
}
</script>

<script setup lang="ts" generic="T">
/*
 * The ONE shared listbox (FAR-2914).
 *
 * A controlled listbox for the `aria-activedescendant` pattern: the caller's
 * text input KEEPS FOCUS and drives the active option by index, so filtering
 * never tears focus out of the field and every keystroke keeps landing there.
 * The primitive owns the ARIA wiring (`role="listbox"` with a name,
 * `role="option"` rows with `aria-selected`, stable ids) and the keyboard
 * contract (arrow navigation, Enter activation, Escape to close) so a surface
 * cannot get the semantics subtly wrong.
 *
 * Because focus never moves into the listbox, the primitive cannot receive
 * keydown events itself. Bind the caller's input to the exposed
 * `handleKeydown` and point its `aria-activedescendant` / `aria-controls` at the
 * exposed `activeOptionId` / `listboxId`:
 *
 *   <Input
 *     :aria-controls="listbox?.listboxId"
 *     :aria-activedescendant="listbox?.activeOptionId"
 *     @keydown="onKeydown"
 *   />
 *   <Listbox ref="listbox" :options="options" :active-index="activeIndex"
 *            @update:active-index="activeIndex = $event" @select="onSelect" />
 *
 * `activeIndex` is caller-driven (selection follows the active option, so
 * `aria-selected` is true on that row only); the primitive emits
 * `update:activeIndex` for arrow moves and hover, `select` for Enter or a
 * click, and `close` for Escape.
 *
 * Row layout is the caller's: pass `optionClass` as a string, or as a function
 * of `(option, index, active)` when the active row needs different classes
 * (the command palette does). The `option` slot renders the row's content and
 * receives `{ option, index, active, selected }`.
 */
import { computed, ref, useAttrs, watch } from 'vue'

defineOptions({ name: 'UiListbox', inheritAttrs: false })

const props = withDefaults(defineProps<{
  options: ListboxOption<T>[]
  /** Caller-driven active option. Clamped to the options range. */
  activeIndex?: number
  /** Accessible name for the listbox. Give one: `ariaLabel` or `ariaLabelledBy`. */
  ariaLabel?: string
  /** Id of the element that names the listbox, when a visible label exists. */
  ariaLabelledBy?: string
  /** Explicit listbox id. Generated when omitted. */
  id?: string
  /** Row layout classes, or a function returning them per option. */
  optionClass?: string | ((option: ListboxOption<T>, index: number, active: boolean) => string)
  /** Root class. Declared so `class` lands on the listbox container. */
  class?: string
}>(), {
  activeIndex: 0,
})

const emit = defineEmits<{
  (e: 'update:activeIndex', index: number): void
  (e: 'select', option: ListboxOption<T>, index: number): void
  (e: 'close'): void
}>()

const attrs = useAttrs()

const listboxId = props.id || nextListboxId()

/**
 * The prop is the source of truth, mirrored locally so a burst of key presses
 * is not lost between emits: the parent applies `update:activeIndex` on its
 * next render, so computing the next row from the prop alone would repeat the
 * same index when two keydowns arrive before that render. Every caller-driven
 * change still comes back through the watcher.
 */
const localActiveIndex = ref(props.activeIndex)
watch(() => props.activeIndex, (value) => {
  localActiveIndex.value = value
})

/**
 * The active index actually rendered. Clamped so a caller whose list shrank
 * still points `aria-activedescendant` at a real row; -1 means "nothing
 * active" (an empty list, or a caller that opted out with a negative index).
 */
const resolvedActiveIndex = computed(() => {
  const count = props.options.length
  if (count === 0) return -1
  if (localActiveIndex.value < 0) return -1
  return Math.min(localActiveIndex.value, count - 1)
})

function optionId(option: ListboxOption<T>, index: number): string {
  return option.id || `${listboxId}-option-${index}`
}

const activeOptionId = computed<string | undefined>(() => {
  const index = resolvedActiveIndex.value
  if (index < 0) return undefined
  return optionId(props.options[index], index)
})

function isActive(index: number): boolean {
  return index === resolvedActiveIndex.value
}

function rowClass(option: ListboxOption<T>, index: number): string {
  if (typeof props.optionClass === 'function') {
    return props.optionClass(option, index, isActive(index))
  }
  return props.optionClass ?? ''
}

function setActive(index: number): void {
  localActiveIndex.value = index
  emit('update:activeIndex', index)
}

/** Arrow navigation clamps at both ends (never wraps), as the surfaces did. */
function moveActive(delta: number): void {
  const count = props.options.length
  if (count === 0) return
  const current = resolvedActiveIndex.value
  const next = current < 0 ? 0 : Math.min(Math.max(current + delta, 0), count - 1)
  setActive(next)
}

function select(option: ListboxOption<T>, index: number): void {
  setActive(index)
  emit('select', option, index)
}

function selectActive(): void {
  const index = resolvedActiveIndex.value
  if (index < 0) return
  const option = props.options[index]
  if (option) emit('select', option, index)
}

/**
 * The keyboard contract, bound by the caller to the FOCUSED input. Returns
 * nothing: an unhandled key falls through to the field's own behaviour.
 */
function handleKeydown(event: KeyboardEvent): void {
  // Named keys are compared case-insensitively: the semantic identity is the
  // key, and DOM implementations are not uniform about the capitalisation of
  // synthetic events.
  switch (event.key.toLowerCase()) {
    case 'arrowdown':
      event.preventDefault()
      moveActive(1)
      return
    case 'arrowup':
      event.preventDefault()
      moveActive(-1)
      return
    case 'enter':
      event.preventDefault()
      selectActive()
      return
    case 'escape':
      event.preventDefault()
      emit('close')
      return
    default:
      return
  }
}

function onOptionClick(option: ListboxOption<T>, index: number): void {
  select(option, index)
}

defineExpose({ handleKeydown, activeOptionId, listboxId, resolvedActiveIndex })
</script>

<template>
  <!-- WAI-ARIA 1.2 combobox popup (Web:S6819 false positive). Focus stays in the
       caller's input and this listbox is driven through aria-activedescendant,
       so the option rows are intentionally not focus stops. No native <select>
       or <datalist> can host the caller-slotted, richly rendered option rows or
       the external-focus keyboard contract this primitive owns. Inline NOSONAR
       is ineffective for Web rules (see sonar-project.properties e2/e3), so
       rule Web:S6819 is excluded for this file there; the accessible structure
       is pinned by frontend/src/__tests__/Listbox.spec.ts. -->
  <div
    v-bind="attrs"
    :id="listboxId"
    role="listbox"
    :class="props.class"
    :aria-label="ariaLabel"
    :aria-labelledby="ariaLabelledBy"
  >
    <div
      v-for="(option, index) in options"
      :id="optionId(option, index)"
      :key="option.id ?? index"
      role="option"
      :data-testid="option.testid"
      :aria-selected="isActive(index) ? 'true' : 'false'"
      :class="rowClass(option, index)"
      @mousedown.prevent
      @click="onOptionClick(option, index)"
      @mouseenter="setActive(index)"
    >
      <slot name="option" :option="option" :index="index" :active="isActive(index)" :selected="isActive(index)">
        {{ option.label }}
      </slot>
    </div>
  </div>
</template>
