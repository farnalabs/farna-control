<script lang="ts">
/**
 * One multi-select option. `value` is the persisted value; the rest is
 * presentation the primitive renders unless a site needs richer content.
 */
export interface CheckboxOption<V extends string | number = string> {
  value: V
  label: string
  description?: string
  disabled?: boolean
  /** `data-testid` on the option's native checkbox. */
  testid?: string
}

/**
 * Module-scoped so every option id is unique across EVERY instance on the page.
 * A counter inside `<script setup>` would run once per instance and give every
 * group the same option ids. Mirrors `Field.vue`'s `nextFieldId` and
 * `RadioGroup.vue`'s `nextRadioGroupName`.
 */
let checkboxGroupCounter = 0

export function nextCheckboxGroupId(): string {
  checkboxGroupCounter += 1
  return `checkbox-group-${checkboxGroupCounter}`
}
</script>

<script setup lang="ts" generic="V extends string | number">
/*
 * The ONE shared multi-select control (FAR-2909).
 *
 * `Checkbox` models a single boolean, so a group bound to an array of values
 * (a notification endpoint's event subscriptions, the library's type filters,
 * the retry events a policy covers) stayed hand-rolled. This composes the
 * shared `Checkbox` per option, so the control styling, the label association
 * and the help/id wiring are shared with every single checkbox in the app.
 *
 * Value contract: `modelValue` is the array of selected values; toggling emits
 * a NEW array that adds the toggled value (in selection order) or removes it,
 * leaving every other selection untouched. A duplicate value in `modelValue` is
 * collapsed on the next toggle, so the array stays a set.
 *
 * Accessibility: give the group a name with `ariaLabel` or `ariaLabelledBy`.
 * The root is a native `<fieldset>` (an implicit `group`), named by its
 * `<legend>` when a text label is supplied or by `aria-labelledby` when the
 * name comes from an external element. Inside a `Field`, `aria-describedby`
 * and `aria-invalid` come from the Field's context, exactly as `RadioGroup`.
 *
 * Layout: `stack` is a vertical list that adds no spacing of its own, so an
 * adopted site keeps its existing rhythm (`space-y-1`); `inline` is the
 * `flex flex-wrap gap-3` row the notification-endpoint pickers used.
 */
import { computed, inject, useAttrs } from 'vue'
import Checkbox from './Checkbox.vue'
import { FIELD_CONTEXT } from './Field.vue'
import type { AriaInvalidValue } from '../../composables/useFieldControl'

type CheckboxLayout = 'stack' | 'inline'

const LAYOUT_CLASS: Record<CheckboxLayout, string> = {
  stack: 'flex flex-col',
  inline: 'flex flex-wrap gap-3',
}

defineOptions({ inheritAttrs: false })

const props = withDefaults(defineProps<{
  modelValue?: V[]
  options: CheckboxOption<V>[]
  /** Accessible name for the group itself. */
  ariaLabel?: string
  /** Id of the element that names the group. */
  ariaLabelledBy?: string
  layout?: CheckboxLayout
  /** Disables every option. */
  disabled?: boolean
  /** Option `<label>` layout. */
  optionClass?: string
  /** Classes for the option label span. */
  labelClass?: string
  /** Classes for the option description span. */
  descriptionClass?: string
  /** Native control classes (size, radius, accent colour). */
  controlClass?: string
  /** Root class. Declared so `class` lands on the group container. */
  class?: string
}>(), {
  layout: 'stack',
})

const emit = defineEmits<{ (e: 'update:modelValue', value: V[]): void }>()

const attrs = useAttrs()
const field = inject(FIELD_CONTEXT, null)

const groupId = nextCheckboxGroupId()

// Passthrough attributes (`data-testid`, other aria-*) must reach the group
// root, not vanish because `inheritAttrs` is off. The two we resolve ourselves
// are excluded so the explicit bindings below stay authoritative.
const rootAttrs = computed(() => {
  const rest = { ...attrs }
  delete rest['aria-describedby']
  delete rest['aria-invalid']
  delete rest['aria-labelledby']
  return rest
})

/**
 * `ariaLabelledBy` is camelCase, so the kebab-case `aria-labelledby` an SFC
 * template writes does not resolve to it (Vue camelises it to `ariaLabelledby`
 * - a different prop name). Accept both spellings: the prop, else the
 * passthrough attribute, which is otherwise rendered on the root unchanged.
 */
const resolvedLabelledBy = computed(
  () => props.ariaLabelledBy ?? (attrs['aria-labelledby'] as string | undefined),
)

const layoutClass = computed(() => LAYOUT_CLASS[props.layout])

const resolvedDescribedBy = computed(() => {
  const ids = [attrs['aria-describedby'] as string | undefined, field?.describedBy.value]
    .filter((value): value is string => Boolean(value))
  return ids.join(' ') || undefined
})

const resolvedAriaInvalid = computed<AriaInvalidValue | undefined>(() => {
  const explicit = attrs['aria-invalid']
  if (typeof explicit === 'string') return explicit as AriaInvalidValue
  if (typeof explicit === 'boolean') return explicit
  return field?.invalid.value ? 'true' : undefined
})

const selected = computed(() => props.modelValue ?? [])

function isChecked(option: CheckboxOption<V>): boolean {
  return selected.value.includes(option.value)
}

/**
 * Explicit per-option id, so each `<label for>` names its OWN control. Without
 * it every `Checkbox` inside a `Field` would inherit the Field's single id.
 */
function optionId(index: number): string {
  return `${groupId}-${index}`
}

function toggle(option: CheckboxOption<V>, checked: boolean): void {
  const rest = selected.value.filter((value) => value !== option.value)
  emit('update:modelValue', checked ? [...rest, option.value] : rest)
}
</script>

<template>
  <fieldset
    v-bind="rootAttrs"
    :class="[layoutClass, 'min-w-0', props.class]"
    :aria-labelledby="resolvedLabelledBy"
    :aria-describedby="resolvedDescribedBy"
    :aria-invalid="resolvedAriaInvalid"
  >
    <!-- Native grouping (Web:S6819): a <fieldset> IS the group, and the
         visually-hidden legend supplies its accessible name without becoming
         a visible caption. Tailwind preflight already zeroes the fieldset's
         default margin and padding, and `min-w-0` restores the div's shrink
         behaviour (a fieldset defaults to `min-inline-size: min-content`). -->
    <legend v-if="ariaLabel" class="sr-only">{{ ariaLabel }}</legend>
    <Checkbox
      v-for="(option, index) in options"
      :id="optionId(index)"
      :key="option.value"
      :model-value="isChecked(option)"
      :disabled="disabled || option.disabled"
      :data-testid="option.testid"
      :wrapper-class="optionClass"
      :control-class="controlClass"
      @update:model-value="toggle(option, $event)"
    >
      <span :class="labelClass">{{ option.label }}</span>
      <span v-if="option.description" :class="descriptionClass">{{ option.description }}</span>
    </Checkbox>
  </fieldset>
</template>
